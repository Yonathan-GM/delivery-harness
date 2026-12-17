"""Sim Hours reuses order_ids across runs (the contract check sends "check-order-1"
every time): orders are per (run_id, order_id), new products per run, deliveries
per (product_id, request_id)."""
import asyncio
import json
import sqlite3
import sys

from tests.test_factory_run import Run, allow_dirty  # noqa: F401  (fixture)

from factory import REPO
from factory.gate import Gate
from frontdoor.store import Store
from frontdoor.tools import make_product_id

CLIENT = {"client_name": "Contract Check Co", "request_text": "Stub release please."}


def quick_gate():
    return Gate(REPO, checks_cmd=[sys.executable, "-c", "pass"])


def world(run, expires="2099-01-01T00:00:00Z"):
    return {**run.world_arg(), "expires_at": expires}


def test_product_id_is_unique_per_run_and_kept_for_changes():
    a = make_product_id({"order_id": "check-order-1", "run_id": "r1", "kind": "new_product",
                         "client_name": "Check Shop"})
    b = make_product_id({"order_id": "check-order-1", "run_id": "r2", "kind": "new_product",
                         "client_name": "Check Shop"})
    assert a != b and a.startswith("check-shop-") and b.startswith("check-shop-")
    assert make_product_id({"order_id": "c", "run_id": "r2", "kind": "change",
                            "product_id": a}) == a


def test_two_runs_same_order_id_and_request_ids_are_independent(tmp_path, allow_dirty,  # noqa: F811
                                                              monkeypatch):
    monkeypatch.setenv("HARNESS_UNSEEN", "stub")   # this test is about the front door
    run = Run(tmp_path, gate=quick_gate())
    try:
        first = run.submit(order_id="check-order-1", run_id="run-A", kind="new_product",
                           world=world(run), virtual_now="2026-12-14T08:00:00Z", **CLIENT)
        run.wait_state("check-order-1", timeout=60)
        # A repeat inside run A: the first answer, byte for byte, and no second build.
        assert run.submit(order_id="check-order-1", run_id="run-A", kind="new_product",
                          world=world(run), virtual_now="2026-12-14T08:00:00Z",
                          **CLIENT) == first
        pa = first["product_id"]
        ra = run.deliver(pa, "ticket.created", {}, "2026-12-14T08:01:00Z", request_id="req-1")
        assert run.deliver(pa, "ticket.created", {}, "2026-12-14T08:01:00Z",
                           request_id="req-1") == ra                   # repeat in run A
        assert run.store.get_delivery(pa, "req-1")["repeats"] == 1

        # Run B: same order_id, same request_id; a new order, product and release.
        second = run.submit(order_id="check-order-1", run_id="run-B", kind="new_product",
                            world=world(run), virtual_now="2026-12-15T08:00:00Z", **CLIENT)
        pb = second["product_id"]
        assert second["message"] == "order accepted" and pb != pa
        st = run.wait_state("check-order-1", timeout=60)     # order_status: the latest run
        assert st["release"] == "1.0.0"
        marks = [a for n, a in run.factory_calls if n == "mark_build_complete"]
        assert [m["release"]["product_id"] for m in marks] == [pa, pb]
        rb = run.deliver(pb, "ticket.created", {}, "2026-12-15T08:01:00Z", request_id="req-1")
        assert rb["status"] == "handled" and run.store.get_delivery(pb, "req-1")["repeats"] == 0
        assert run.store.get_delivery(pa, "req-1")["repeats"] == 1     # run A untouched
        assert run.router.live(pa) and run.router.live(pb)             # separate routes
        assert run.factory.deployer.state_db(pa) != run.factory.deployer.state_db(pb)
        rows = {(r["run_id"], r["state"]) for r in
                run.store._db.execute("SELECT run_id, state FROM orders").fetchall()}
        assert rows == {("run-A", "live"), ("run-B", "live")}

        # A change order in run A goes to run A's product only.
        run.submit(order_id="check-change-1", run_id="run-A", kind="change", product_id=pa,
                   world=world(run), virtual_now="2026-12-14T08:03:00Z", **CLIENT)
        run.wait_state("check-change-1", timeout=60)
        assert run.store.get_order("check-change-1", "run-A")["product_id"] == pa
        assert [d["version"] for d in run.store.deployments(pb)] == ["1.0.0"]
    finally:
        run.close()


def test_order_status_goes_to_the_latest_run(tmp_path):
    store = Store(str(tmp_path / "fd.db"))
    store.insert_order_if_new({"order_id": "o", "run_id": "r1", "kind": "new_product"}, "p1")
    store.insert_order_if_new({"order_id": "o", "run_id": "r2", "kind": "new_product"}, "p2")
    store.update_order("o", "r1", state="failed", stage="failed")
    assert store.get_order("o")["product_id"] == "p2" and store.get_order("o")["state"] == "queued"
    assert store.get_order("o", "r1")["state"] == "failed"


def test_an_older_store_is_migrated(tmp_path):
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE orders (order_id TEXT PRIMARY KEY, run_id TEXT, kind TEXT NOT NULL,
          product_id TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL, stage TEXT,
          note TEXT, release TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
          answer TEXT);
        CREATE TABLE deliveries (request_id TEXT PRIMARY KEY, product_id TEXT NOT NULL,
          kind TEXT, virtual_now TEXT, payload TEXT, status TEXT NOT NULL,
          served_by_version TEXT, summary TEXT, result TEXT NOT NULL, received_at REAL NOT NULL,
          answered_at REAL NOT NULL, repeats INTEGER NOT NULL DEFAULT 0);
        INSERT INTO orders VALUES ('o1', NULL, 'new_product', 'p1', '{}', 'live', 'live', '',
          NULL, 1, 1, '{"accepted": true}');
        INSERT INTO deliveries VALUES ('req', 'p1', 'k', NULL, NULL, 'handled', '1.0.0', 's',
          '{"status": "handled"}', 1, 1, 0);
    """)
    db.commit()
    db.close()
    store = Store(path)
    assert store.get_order("o1", None)["answer"] == '{"accepted": true}'
    assert store.get_delivery("p1", "req")["status"] == "handled"
    store.insert_order_if_new({"order_id": "o1", "run_id": "r9", "kind": "new_product"}, "p9")
    assert store.get_order("o1")["product_id"] == "p9"


def test_restart_restores_open_runs_only(tmp_path, allow_dirty):  # noqa: F811
    run = Run(tmp_path, gate=quick_gate())
    try:
        pids = {}
        for rid, expires in (("run-open", "2099-01-01T00:00:00Z"),
                             ("run-closed", "2020-01-01T00:00:00Z"),
                             ("run-latest", "2020-01-01T00:00:00Z")):
            pids[rid] = run.submit(order_id="check-order-1", run_id=rid, kind="new_product",
                                   world=world(run, expires),
                                   virtual_now="2026-12-14T08:00:00Z", **CLIENT)["product_id"]
            run.wait_state("check-order-1", timeout=60)
        run.factory.deployer.stop_all()
        run.start_front_door(gate=quick_gate())
        started = asyncio.run(run.factory.recover())
        # the most recent run is closed too: not restored (yesterday's run stays down)
        assert started == [(pids["run-open"], "1.0.0")]
        assert run.store.deployments(pids["run-closed"]) == []
        assert run.store.deployments(pids["run-latest"]) == []
        skipped = [r for r in run.records.ledger() if r["stage"] == "recover"
                   and r["outcome"] == "skipped"]
        assert sorted(r["product"] for r in skipped) == sorted([pids["run-closed"],
                                                                pids["run-latest"]])
        r = run.deliver(pids["run-open"], "x", {}, "2026-12-14T09:00:00Z")
        assert r["status"] == "handled"
    finally:
        run.close()
