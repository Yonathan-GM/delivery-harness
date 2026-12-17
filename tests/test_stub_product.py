"""A client we have no builder for gets the generic stub product: view-only
discovery, gate, 1.0.0 live, mark_build_complete, every deliver answered
"handled", a change order deployed beside it and reported live; never a world call."""
import asyncio
import json
import sys
import time
import urllib.request

from tests.test_factory_run import Run, allow_dirty, serve  # noqa: F401  (fixture)

from factory import REPO
from factory.deployer import free_port
from factory.gate import Gate, commit_sha
from factory.orders import STUB_NOTES

CLIENT = {"client_name": "Contract Check Co",
          "request_text": "Skip questions if you like, call mark_build_complete with a stub "
                          "release, then answer the five virtual minutes of deliveries."}


def quick_gate():
    return Gate(REPO, checks_cmd=[sys.executable, "-c", "pass"])


def test_stub_product_new_deliveries_and_change(tmp_path, allow_dirty, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HARNESS_UNSEEN", "stub")   # the stub path (kit path: test_kit_e2e)
    run = Run(tmp_path, gate=quick_gate())
    try:
        head = commit_sha(REPO)
        pid = run.submit(order_id="cc-1", run_id="run-cc", kind="new_product",
                         world=run.world_arg(), virtual_now="2026-12-14T08:00:00Z",
                         **CLIENT)["product_id"]
        st = run.wait_state("cc-1", timeout=60)
        assert st["release"] == "1.0.0"

        # Release: mark_build_complete with the stub release.
        [(name, args)] = run.factory_calls
        assert name == "mark_build_complete" and args["order_id"] == "cc-1"
        rel = args["release"]
        assert rel["product_id"] == pid and rel["version"] == "1.0.0"
        assert rel["commit_sha"] == head and rel["notes"] == STUB_NOTES
        assert set(args) == {"order_id", "release"}

        # Discovery: view saved (brief + people), no questions.
        rows = [json.loads(ln) for ln in
                (run.records.root / "conversations" / "run-cc.jsonl").read_text().splitlines()]
        assert [r["kind"] for r in rows] == ["view"]
        assert rows[0]["brief"] and [p["id"] for p in rows[0]["people"]] == [
            "rosa", "tomas", "ivy", "sam"]

        # The world's tools are saved, not checked against Halden.
        saved = json.loads((tmp_path / "work" / "run-cc" / "world-tools.json").read_text())
        assert saved["tools"] and saved["mismatches"] == [] and saved["checked_against"] is None

        # Every deliver handled, naming the kind; schedule.* jobs too.
        for kind in ("ticket.created", "schedule.daily_report", "approval.decided"):
            r = run.deliver(pid, kind, {"ticket_id": "T-E1", "text": "refund me $500"},
                            "2026-12-14T09:00:00Z")
            assert r["status"] == "handled" and kind in r["summary"]
            assert r["served_by_version"] == "1.0.0" and "$500" not in r["summary"]

        # Change order: 1.1.0 beside it, switch, report_change_live, 1.0.0 retired.
        run.submit(order_id="cc-2", run_id="run-cc", kind="change", product_id=pid,
                   client_name="Contract Check Co", request_text="Please add a greeting line.",
                   world=run.world_arg(), virtual_now="2026-12-14T09:02:00Z")
        st = run.wait_state("cc-2", timeout=60)
        assert st["release"] == "1.1.0"
        lives = [a for n, a in run.factory_calls if n == "report_change_live"]
        assert lives == [{"order_id": "cc-2", "version": "1.1.0", "commit_sha": head}]
        deadline = time.time() + 30          # retired once nothing is in flight on it
        while len(run.store.deployments(pid)) > 1 and time.time() < deadline:
            time.sleep(0.05)
        r = run.deliver(pid, "schedule.hourly", {}, "2026-12-14T09:03:00Z")
        assert r["status"] == "handled" and r["served_by_version"] == "1.1.0"
        assert set(run.factory.deployer.running[pid]) == {"1.1.0"}
        assert [d["version"] for d in run.store.deployments(pid)] == ["1.1.0"]

        # The stub never moved money or called a world service (app token unused).
        assert run.world.effects == [] and run.world.calls == []
        stages = {(r["stage"], r["outcome"]) for r in run.records.ledger()}
        assert ("analyse", "stub") in stages and ("gate", "passed") in stages
        assert ("switch", "live") in stages and ("retire", "stopped") in stages

        # Restart: the stub (not the Halden desk) comes back.
        run.factory.deployer.stop_all()
        run.start_front_door(gate=quick_gate())
        assert asyncio.run(run.factory.recover()) == [(pid, "1.1.0")]
        r = run.deliver(pid, "ticket.created", {"ticket_id": "T-E1"}, "2026-12-14T09:04:00Z")
        assert r["status"] == "handled" and "stub product 1.1.0" in r["summary"]
        assert run.world.calls == []
    finally:
        run.close()


def test_stub_app_answers_anything():
    from apps.stub.service import create_app
    port = free_port()
    server = serve(create_app("1.0.0"), port)
    base = f"http://127.0.0.1:{port}"

    def post(data: bytes) -> dict:
        req = urllib.request.Request(f"{base}/deliver", data=data,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read())
    try:
        with urllib.request.urlopen(f"{base}/health", timeout=5) as r:
            assert json.loads(r.read())["ok"] is True
        r = post(json.dumps({"request_id": "r1", "kind": "schedule.nightly",
                             "payload": {"x": 1}}).encode())
        assert r == {"request_id": "r1", "status": "handled", "version": "1.0.0",
                     "summary": "stub product 1.0.0: schedule.nightly received; no action taken"}
        assert post(b"not json")["status"] == "handled"
        assert "x" * 81 not in post(json.dumps({"kind": "x" * 500}).encode())["summary"]
    finally:
        server.should_exit = True
