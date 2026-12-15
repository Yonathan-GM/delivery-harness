"""SQLite store for orders and deliveries.

Deliveries are keyed by request_id: the first final result is kept and
returned again for any repeat, so a repeat changes nothing.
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
"""

ORDER_STATES = {"queued", "discovering", "building", "testing", "deploying", "live", "failed"}


class Store:
    def __init__(self, path: str):
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()

    # ---- orders -------------------------------------------------------
    def insert_order_if_new(self, order: dict, product_id: str) -> tuple[dict, bool]:
        """Returns (row, created). The same order_id twice is one order."""
        now = time.time()
        with self._lock:
            row = self._db.execute("SELECT * FROM orders WHERE order_id=?",
                                   (order["order_id"],)).fetchone()
            if row:
                return dict(row), False
            self._db.execute(
                "INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (order["order_id"], order.get("run_id"), order["kind"], product_id,
                 json.dumps(order), "queued", "received", "", None, now, now))
            row = self._db.execute("SELECT * FROM orders WHERE order_id=?",
                                   (order["order_id"],)).fetchone()
            return dict(row), True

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
