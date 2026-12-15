"""SQLite store for orders and deliveries.

Deliveries are keyed by request_id: the first final result is kept and
returned again for any repeat, so a repeat changes nothing.

Deployments record each running product version with what is needed to start
it again after a restart (including world tokens: this file lives in the
gitignored workdir, and tokens are never logged).
"""
import json
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
  order_id    TEXT PRIMARY KEY,
  run_id      TEXT,
  kind        TEXT NOT NULL,
  product_id  TEXT NOT NULL,
  payload     TEXT NOT NULL,
  state       TEXT NOT NULL,
  stage       TEXT,
  note        TEXT,
  release     TEXT,
  created_at  REAL NOT NULL,
  updated_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
  request_id        TEXT PRIMARY KEY,
  product_id        TEXT NOT NULL,
  kind              TEXT,
  virtual_now       TEXT,
  payload           TEXT,
  status            TEXT NOT NULL,
  served_by_version TEXT,
  summary           TEXT,
  result            TEXT NOT NULL,
  received_at       REAL NOT NULL,
  answered_at       REAL NOT NULL,
  repeats           INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS webhook_responses (
  webhook_id   TEXT PRIMARY KEY,
  status       INTEGER NOT NULL,
  media_type   TEXT,
  body         BLOB NOT NULL,
  created_at   REAL NOT NULL,
  repeats      INTEGER NOT NULL DEFAULT 0
);
"""

DEPLOYMENTS = """
CREATE TABLE IF NOT EXISTS deployments (
  product_id     TEXT NOT NULL,
  version        TEXT NOT NULL,
  policy_version TEXT,
  live           INTEGER NOT NULL DEFAULT 0,
  mcp_url        TEXT,
  app_token      TEXT,
  factory_token  TEXT,
  order_id       TEXT,
  base_url       TEXT,
  updated_at     REAL NOT NULL,
  PRIMARY KEY (product_id, version)
);
"""

ORDER_STATES = {"queued", "discovering", "building", "testing", "deploying", "live", "failed"}


class Store:
    def __init__(self, path: str):
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._db.executescript(DEPLOYMENTS)
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(deployments)")}
        if "model_gateway" not in cols:  # added after the table first shipped
            self._db.execute("ALTER TABLE deployments ADD COLUMN model_gateway TEXT")
        if "answer" not in {r[1] for r in self._db.execute("PRAGMA table_info(orders)")}:
            # submit_order's first answer, returned unchanged to every repeat
            self._db.execute("ALTER TABLE orders ADD COLUMN answer TEXT")
        self._lock = threading.Lock()

    # ---- orders -------------------------------------------------------
    def insert_order_if_new(self, order: dict, product_id: str,
                            answer: dict | None = None) -> tuple[dict, bool]:
        """Returns (row, created). The same order_id twice is one order; answer is
        stored with it (row["answer"]) so every repeat gets the first answer."""
        now = time.time()
        with self._lock:
            row = self._db.execute("SELECT * FROM orders WHERE order_id=?",
                                   (order["order_id"],)).fetchone()
            if row:
                return dict(row), False
            self._db.execute(
                "INSERT INTO orders (order_id, run_id, kind, product_id, payload, state, stage, "
                "note, release, created_at, updated_at, answer) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (order["order_id"], order.get("run_id"), order["kind"], product_id,
                 json.dumps(order), "queued", "received", "", None, now, now,
                 json.dumps(answer) if answer is not None else None))
            row = self._db.execute("SELECT * FROM orders WHERE order_id=?",
                                   (order["order_id"],)).fetchone()
            return dict(row), True

    def order_for_run(self, run_id: str) -> dict | None:
        """The run's new_product order (its product and world), else its latest order."""
        row = self._db.execute(
            "SELECT * FROM orders WHERE run_id=? ORDER BY kind='new_product' DESC, created_at "
            "LIMIT 1", (run_id,)).fetchone()
        return dict(row) if row else None

    def get_order(self, order_id: str) -> dict | None:
        row = self._db.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        return dict(row) if row else None

    def update_order(self, order_id: str, *, state: str | None = None, stage: str | None = None,
                     note: str | None = None, release: dict | None = None) -> None:
        if state is not None and state not in ORDER_STATES:
            raise ValueError(f"unknown state {state}")
        sets, vals = ["updated_at=?"], [time.time()]
        for col, val in (("state", state), ("stage", stage), ("note", note)):
            if val is not None:
                sets.append(f"{col}=?")
                vals.append(val)
        if release is not None:
            sets.append("release=?")
            vals.append(json.dumps(release))
        with self._lock:
            self._db.execute(f"UPDATE orders SET {', '.join(sets)} WHERE order_id=?",
                             (*vals, order_id))

    # ---- deliveries ---------------------------------------------------
    def get_delivery(self, request_id: str) -> dict | None:
        row = self._db.execute("SELECT * FROM deliveries WHERE request_id=?",
                               (request_id,)).fetchone()
        return dict(row) if row else None

    def mark_repeat(self, request_id: str) -> None:
        with self._lock:
            self._db.execute("UPDATE deliveries SET repeats=repeats+1 WHERE request_id=?",
                             (request_id,))

    def save_delivery(self, args: dict, result: dict, received_at: float) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO deliveries VALUES (?,?,?,?,?,?,?,?,?,?,?,0)",
                (args["request_id"], args["product_id"], args.get("kind"),
                 args.get("virtual_now"), json.dumps(args.get("payload")),
                 result["status"], result.get("served_by_version"), result.get("summary"),
                 json.dumps(result), received_at, time.time()))

    def export_deliveries(self) -> list[dict]:
        rows = self._db.execute(
            "SELECT request_id, product_id, kind, virtual_now, status, served_by_version, "
            "summary, received_at, answered_at, repeats FROM deliveries ORDER BY received_at"
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- webhook messages (Standard Webhooks webhook-id) ---------------
    def get_webhook_response(self, webhook_id: str) -> dict | None:
        """The exact response a webhook-id got the first time, counting this repeat."""
        with self._lock:
            row = self._db.execute(
                "SELECT status, media_type, body FROM webhook_responses WHERE webhook_id=?",
                (webhook_id,)).fetchone()
            if row:
                self._db.execute("UPDATE webhook_responses SET repeats=repeats+1 "
                                 "WHERE webhook_id=?", (webhook_id,))
        return dict(row) if row else None

    def save_webhook_response(self, webhook_id: str, status: int, media_type: str | None,
                              body: bytes) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO webhook_responses (webhook_id, status, media_type, body, "
                "created_at) VALUES (?,?,?,?,?)",
                (webhook_id, status, media_type, body, time.time()))

    # ---- deployments --------------------------------------------------
    def save_deployment(self, product_id: str, version: str, *, policy_version: str | None,
                        mcp_url: str | None, app_token: str | None, factory_token: str | None,
                        order_id: str | None, base_url: str | None,
                        model_gateway: dict | None = None) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO deployments (product_id, version, policy_version, live, mcp_url, "
                "app_token, factory_token, order_id, base_url, updated_at, model_gateway) "
                "VALUES (?,?,?,0,?,?,?,?,?,?,?) ON CONFLICT(product_id, version) DO UPDATE SET "
                "policy_version=excluded.policy_version, mcp_url=excluded.mcp_url, "
                "app_token=excluded.app_token, factory_token=excluded.factory_token, "
                "order_id=excluded.order_id, base_url=excluded.base_url, "
                "updated_at=excluded.updated_at, model_gateway=excluded.model_gateway",
                (product_id, version, policy_version, mcp_url, app_token, factory_token,
                 order_id, base_url, time.time(),
                 json.dumps(model_gateway) if model_gateway else None))

    def set_live(self, product_id: str, version: str) -> None:
        """Mark one version live for the product (and every other one not live)."""
        with self._lock:
            self._db.execute("UPDATE deployments SET live=(version=?), updated_at=? "
                             "WHERE product_id=?", (version, time.time(), product_id))

    def remove_deployment(self, product_id: str, version: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM deployments WHERE product_id=? AND version=?",
                             (product_id, version))

    def deployments(self, product_id: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM deployments", ()
        if product_id:
            sql, args = sql + " WHERE product_id=?", (product_id,)
        rows = [dict(r) for r in self._db.execute(sql + " ORDER BY updated_at", args).fetchall()]
        for r in rows:
            r["model_gateway"] = json.loads(r["model_gateway"]) if r.get("model_gateway") else None
        return rows

    def live_deployments(self) -> list[dict]:
        return [d for d in self.deployments() if d["live"]]
