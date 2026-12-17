"""State shared by every version of a product (one SQLite file per product).

A newer version pointed at the same file can finish what an older one started:
pending approvals, half-run decisions and the world calls already made.

Generic: "ticket_id" is any subject a decision is about (a ticket, or
"job:<job>:<week>" for scheduled work).

- decisions: one row per (ticket_id, msg_key). state in_progress -> complete |
  deferred. A decision is complete only after all its actions succeeded; a
  retry of an in_progress one resumes it.
- approvals: pending -> executing -> done | rejected. Held actions live here,
  with the virtual time the approval was requested (for the backup poll).
- early_decisions: an approval.decided that arrived before its approval was
  saved (webhooks can be reordered); applied as soon as the approval exists.
- settlements: refund.settled events (refund_id -> order, amount, status).
- done_actions: idempotency_key -> world result. Finished calls are never re-sent.
- policy_changes: (effective_at virtual time, policy_version). Written by the
  factory when a change order arrives; every version picks a ticket's policy
  from the row in force when the ticket was opened.
- ticket_opened: first virtual time each ticket was seen (its "opened" time).
- reader_cache: hash(model, ticket text) -> Facts, so the same text gives the
  same facts on any version and on a re-sent request.
- configs: name -> a kit product's policy values (the mold's constants), so a
  change recorded by the factory reaches every version, old ones included.
- model_calls: every model call (provider, model, tokens, latency, outcome).
  Never ticket text or keys.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
  ticket_id      TEXT NOT NULL,
  msg_key        TEXT NOT NULL,
  policy_version TEXT NOT NULL,
  served_by      TEXT,
  inputs         TEXT NOT NULL,
  decision       TEXT NOT NULL,
  state          TEXT NOT NULL,
  result         TEXT,
  updated_at     REAL NOT NULL,
  PRIMARY KEY (ticket_id, msg_key)
);
CREATE TABLE IF NOT EXISTS approvals (
  approval_id TEXT PRIMARY KEY,
  ticket_id   TEXT NOT NULL,
  msg_key     TEXT NOT NULL,
  held        TEXT NOT NULL,
  state       TEXT NOT NULL,
  outcome     TEXT,
  event_ids   TEXT NOT NULL DEFAULT '[]',
  updated_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS policy_changes (
  effective_at   TEXT PRIMARY KEY,
  policy_version TEXT NOT NULL,
  order_id       TEXT,
  recorded_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ticket_opened (
  ticket_id TEXT PRIMARY KEY,
  opened_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reader_cache (
  cache_key  TEXT PRIMARY KEY,
  model      TEXT NOT NULL,
  facts      TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS model_calls (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  at                REAL NOT NULL,
  ticket_id         TEXT,
  provider          TEXT NOT NULL,
  model             TEXT NOT NULL,
  prompt_tokens     INTEGER,
  completion_tokens INTEGER,
  latency_ms        INTEGER NOT NULL,
  outcome           TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS early_decisions (
  approval_id TEXT PRIMARY KEY,
  outcome     TEXT NOT NULL,
  event_id    TEXT,
  at          REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settlements (
  refund_id    TEXT PRIMARY KEY,
  order_id     TEXT,
  amount_cents INTEGER,
  status       TEXT,
  event_id     TEXT,
  settled_at   TEXT,
  at           REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS configs (
  name       TEXT PRIMARY KEY,
  config     TEXT NOT NULL,
  at         REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS done_actions (
  idempotency_key TEXT PRIMARY KEY,
  tool            TEXT NOT NULL,
  result          TEXT NOT NULL,
  served_by       TEXT,
  at              REAL NOT NULL
);
"""


BEGINNING = "0001-01-01T00:00:00.000000+00:00"


def to_utc_iso(value: str) -> str:
    """Normalise a virtual time to one sortable form: UTC, microseconds."""
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def default_path() -> str:
    path = (os.environ.get("KIT_STATE_DB") or os.environ.get("HALDEN_STATE_DB")
            or os.path.abspath("./work/halden_state.sqlite3"))
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    return path


class State:
    def __init__(self, path: str | None = None):
        self.path = path or default_path()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None,
                                   timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=10000")
        self._db.executescript(SCHEMA)
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(approvals)")}
        if "requested_at" not in cols:  # added with the approval backup poll
            self._db.execute("ALTER TABLE approvals ADD COLUMN requested_at TEXT")
        self._lock = threading.Lock()

    def _one(self, sql: str, args=()) -> dict | None:
        with self._lock:
            row = self._db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _exec(self, sql: str, args=()) -> int:
        with self._lock:
            return self._db.execute(sql, args).rowcount

    # ---- decisions
    def get_decision(self, ticket_id: str, msg_key: str) -> dict | None:
        row = self._one("SELECT * FROM decisions WHERE ticket_id=? AND msg_key=?",
                        (ticket_id, msg_key))
        if row:
            row["inputs"] = json.loads(row["inputs"])
            row["decision"] = json.loads(row["decision"])
            row["result"] = json.loads(row["result"]) if row["result"] else None
        return row

    def latest_finished_decision(self, ticket_id: str) -> dict | None:
        """The newest complete or deferred decision for a ticket, any message."""
        row = self._one("SELECT * FROM decisions WHERE ticket_id=? AND state IN "
                        "('complete','deferred') ORDER BY updated_at DESC LIMIT 1", (ticket_id,))
        if row:
            row["result"] = json.loads(row["result"]) if row["result"] else None
        return row

    def start_decision(self, ticket_id, msg_key, policy_version, served_by, inputs: dict,
                       decision: dict) -> bool:
        """Insert as in_progress. False if another worker got there first."""
        return self._exec(
            "INSERT OR IGNORE INTO decisions VALUES (?,?,?,?,?,?,?,?,?)",
            (ticket_id, msg_key, policy_version, served_by, json.dumps(inputs),
             json.dumps(decision), "in_progress", None, time.time())) == 1

    def update_decision(self, ticket_id, msg_key, inputs: dict, decision: dict) -> None:
        self._exec("UPDATE decisions SET inputs=?, decision=?, updated_at=? "
                   "WHERE ticket_id=? AND msg_key=?",
                   (json.dumps(inputs), json.dumps(decision), time.time(), ticket_id, msg_key))

    def finish_decision(self, ticket_id, msg_key, state: str, result: dict) -> None:
        assert state in ("complete", "deferred")
        self._exec("UPDATE decisions SET state=?, result=?, updated_at=? "
                   "WHERE ticket_id=? AND msg_key=?",
                   (state, json.dumps(result), time.time(), ticket_id, msg_key))

    # ---- approvals
    def save_approval(self, approval_id: str, ticket_id: str, msg_key: str, held: list,
                      requested_at: str | None = None) -> None:
        """requested_at: the virtual time the approval was requested."""
        self._exec("INSERT OR IGNORE INTO approvals (approval_id, ticket_id, msg_key, held, "
                   "state, updated_at, requested_at) VALUES (?,?,?,?,?,?,?)",
                   (approval_id, ticket_id, msg_key, json.dumps(held), "pending", time.time(),
                    to_utc_iso(requested_at) if requested_at else None))

    def stale_approvals(self, virtual_now: str, minutes: int) -> list[str]:
        """Pending approvals requested at least `minutes` virtual minutes ago."""
        cutoff = (datetime.fromisoformat(to_utc_iso(virtual_now)) - timedelta(minutes=minutes))
        with self._lock:
            rows = self._db.execute(
                "SELECT approval_id FROM approvals WHERE state='pending' AND requested_at "
                "IS NOT NULL AND requested_at<=? ORDER BY requested_at",
                (cutoff.isoformat(timespec="microseconds"),)).fetchall()
        return [r["approval_id"] for r in rows]

    def save_early_decision(self, approval_id: str, outcome: str, event_id: str | None) -> None:
        self._exec("INSERT OR IGNORE INTO early_decisions VALUES (?,?,?,?)",
                   (approval_id, outcome, event_id, time.time()))

    def pop_early_decision(self, approval_id: str) -> dict | None:
        row = self._one("SELECT * FROM early_decisions WHERE approval_id=?", (approval_id,))
        if row:
            self._exec("DELETE FROM early_decisions WHERE approval_id=?", (approval_id,))
        return row

    def record_settlement(self, refund_id: str, order_id, amount_cents, status, event_id,
                          settled_at) -> bool:
        """True the first time a refund_id is recorded."""
        return self._exec("INSERT OR IGNORE INTO settlements VALUES (?,?,?,?,?,?,?)",
                          (refund_id, order_id, amount_cents, status, event_id, settled_at,
                           time.time())) == 1

    def settlements(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute("SELECT * FROM settlements ORDER BY at")]

    def get_approval(self, approval_id: str) -> dict | None:
        row = self._one("SELECT * FROM approvals WHERE approval_id=?", (approval_id,))
        if row:
            row["held"] = json.loads(row["held"])
            row["event_ids"] = json.loads(row["event_ids"])
        return row

    def find_open_approval_for_ticket(self, ticket_id: str) -> dict | None:
        row = self._one("SELECT approval_id FROM approvals WHERE ticket_id=? "
                        "ORDER BY updated_at DESC LIMIT 1", (ticket_id,))
        return self.get_approval(row["approval_id"]) if row else None

    def claim_approval(self, approval_id: str, outcome: str, event_id: str | None) -> bool:
        """pending -> executing. An executing one (a crashed earlier attempt) may be
        resumed with the same outcome. False if already finished."""
        row = self.get_approval(approval_id)
        if not row or row["state"] in ("done", "rejected"):
            return False
        if row["state"] == "executing" and row["outcome"] not in (None, outcome):
            return False
        events = row["event_ids"] + ([event_id] if event_id else [])
        return self._exec("UPDATE approvals SET state='executing', outcome=?, event_ids=?, "
                          "updated_at=? WHERE approval_id=? AND state IN ('pending','executing')",
                          (outcome, json.dumps(events), time.time(), approval_id)) == 1

    def note_event(self, approval_id: str, event_id: str | None) -> None:
        row = self.get_approval(approval_id)
        if row and event_id:
            self._exec("UPDATE approvals SET event_ids=? WHERE approval_id=?",
                       (json.dumps(row["event_ids"] + [event_id]), approval_id))

    def finish_approval(self, approval_id: str, state: str) -> None:
        assert state in ("done", "rejected")
        self._exec("UPDATE approvals SET state=?, updated_at=? WHERE approval_id=?",
                   (state, time.time(), approval_id))

    # ---- policy by virtual time
    def set_policy_change(self, effective_at: str, policy_version: str,
                          order_id: str | None = None) -> None:
        self._exec("INSERT OR REPLACE INTO policy_changes VALUES (?,?,?,?)",
                   (to_utc_iso(effective_at), policy_version, order_id, time.time()))

    def remove_policy_change(self, effective_at: str) -> None:
        self._exec("DELETE FROM policy_changes WHERE effective_at=?", (to_utc_iso(effective_at),))

    def policy_for(self, opened_at: str) -> str | None:
        row = self._one("SELECT policy_version FROM policy_changes WHERE effective_at<=? "
                        "ORDER BY effective_at DESC LIMIT 1", (to_utc_iso(opened_at),))
        return row["policy_version"] if row else None

    def ticket_opened(self, ticket_id: str, virtual_now: str) -> str:
        """Record the first time a ticket is seen; return that time."""
        self._exec("INSERT OR IGNORE INTO ticket_opened VALUES (?,?)",
                   (ticket_id, to_utc_iso(virtual_now)))
        return self._one("SELECT opened_at FROM ticket_opened WHERE ticket_id=?",
                         (ticket_id,))["opened_at"]

    # ---- named policy configs (kit products: the mold's values per policy version)
    def save_config(self, name: str, config: dict, replace: bool = False) -> None:
        verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
        self._exec(f"{verb} INTO configs VALUES (?,?,?)", (name, json.dumps(config), time.time()))

    def get_config(self, name: str) -> dict | None:
        row = self._one("SELECT config FROM configs WHERE name=?", (name,))
        return json.loads(row["config"]) if row else None

    # ---- reader cache and model calls
    def reader_cache_get(self, key: str) -> dict | None:
        row = self._one("SELECT facts FROM reader_cache WHERE cache_key=?", (key,))
        return json.loads(row["facts"]) if row else None

    def reader_cache_put(self, key: str, model: str, facts: dict) -> None:
        self._exec("INSERT OR IGNORE INTO reader_cache VALUES (?,?,?,?)",
                   (key, model, json.dumps(facts), time.time()))

    def record_model_call(self, *, ticket_id, provider, model, prompt_tokens,
                          completion_tokens, latency_ms, outcome) -> None:
        self._exec("INSERT INTO model_calls (at, ticket_id, provider, model, prompt_tokens, "
                   "completion_tokens, latency_ms, outcome) VALUES (?,?,?,?,?,?,?,?)",
                   (time.time(), ticket_id, provider, model, prompt_tokens, completion_tokens,
                    latency_ms, outcome[:200]))

    def model_calls(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(
                "SELECT * FROM model_calls ORDER BY id").fetchall()]

    # ---- done actions
    def done_result(self, key: str) -> dict | None:
        row = self._one("SELECT result FROM done_actions WHERE idempotency_key=?", (key,))
        return json.loads(row["result"]) if row else None

    def record_done(self, key: str, tool: str, result, served_by: str) -> None:
        self._exec("INSERT OR IGNORE INTO done_actions VALUES (?,?,?,?,?)",
                   (key, tool, json.dumps(result), served_by, time.time()))

    def count_done(self, tool: str | None = None) -> int:
        if tool:
            return self._one("SELECT COUNT(*) n FROM done_actions WHERE tool=?", (tool,))["n"]
        return self._one("SELECT COUNT(*) n FROM done_actions")["n"]
