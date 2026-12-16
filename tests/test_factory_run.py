"""A full fake run: Sim Hours -> front door -> factory -> app processes -> world.

The world is a FakeWorld behind a small MCP server (same tool names and
arguments as the brief). The front door, factory, deployer and app versions
are the real code; app versions run as real processes.
"""
import asyncio
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

# Same values as tests/test_frontdoor.py: settings are read once at import,
# and this module may be collected first.
os.environ["SIMHOURS_SECRET"] = "test-secret"
os.environ["SIMHOURS_SIGNING_SECRET"] = "test-secret"
os.environ["DELIVER_DEADLINE"] = "20"
os.environ["HARNESS_ALLOW_HTTP_WORLD"] = "1"  # the fake world below is local http

import pytest  # noqa: E402
import uvicorn  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import JSONResponse, Response  # noqa: E402
from starlette.routing import Route  # noqa: E402

from apps.halden.state import State  # noqa: E402
from apps.halden.world import (FakeWorld, ServiceUnavailable, WorldRefused,  # noqa: E402
                               fake_tools_list, from_world_args)
from factory import REPO  # noqa: E402
from factory.deployer import Deployer, free_port  # noqa: E402
from factory.gate import Gate, commit_sha  # noqa: E402
from factory.orders import Factory  # noqa: E402
from factory.records import Records  # noqa: E402
from frontdoor import auth  # noqa: E402
from frontdoor.app import create_app  # noqa: E402
from frontdoor.config import settings  # noqa: E402
from frontdoor.router import Router  # noqa: E402
from frontdoor.store import Store  # noqa: E402

APP_TOKEN, FACTORY_TOKEN = "app-token-test", "factory-token-test"
HOLIDAY = ("Our holiday returns policy starts now. Orders delivered from November 15 to "
           "December 31 get 45 days for a full refund; other orders keep 30. Store credit for "
           "late returns gets a 10% bonus on the credit amount, after the label fee. And finance "
           "wants to see more of the refunds: the approval limit drops to $150.")


# ---------------------------------------------------------------- servers
def serve(app, port):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(200):
        if server.started:
            return server
        time.sleep(0.02)
    raise RuntimeError("server did not start")


FACTORY_TOOLS = {"mark_build_complete", "report_change_live", "view", "ask_person"}
PEOPLE = [{"id": "rosa", "display_name": "Rosa Lind", "role": "Owner"},
          {"id": "tomas", "display_name": "Tomás Ruiz", "role": "Returns lead"},
          {"id": "ivy", "display_name": "Ivy Chen", "role": "Finance"},
          {"id": "sam", "display_name": "Sam Okoro", "role": "IT"}]


def fake_world_mcp(world: FakeWorld, factory_calls: list):
    """MCP (JSON responses) over a FakeWorld; checks which token each tool needs."""
    def result(data, is_error=False):
        return {"content": [{"type": "text", "text": json.dumps(data)}],
                "structuredContent": data, "isError": is_error}

    async def mcp(request: Request):
        msg = await request.json()
        if msg.get("id") is None:
            return Response(status_code=202)
        reply = {"jsonrpc": "2.0", "id": msg["id"]}
        if msg["method"] == "initialize":
            return JSONResponse({**reply, "result": {"protocolVersion": "2025-06-18",
                                                     "capabilities": {"tools": {}},
                                                     "serverInfo": {"name": "fake-world"}}})
        if msg["method"] == "tools/list":
            factory = [{"name": n, "inputSchema": {"type": "object"}} for n in FACTORY_TOOLS]
            return JSONResponse({**reply, "result": {"tools": fake_tools_list() + factory}})
        name = msg["params"]["name"]
        args = msg["params"].get("arguments") or {}
        token = request.headers.get("authorization", "")
        need = FACTORY_TOKEN if name in FACTORY_TOOLS else APP_TOKEN
        if token != f"Bearer {need}":
            return JSONResponse({**reply, "result": result({"error": "wrong token"}, True)})
        if name == "view":
            return JSONResponse({**reply, "result": result({"brief": "Halden Trail",
                                                            "people": PEOPLE, "phase": 1})})
        if name == "ask_person":
            return JSONResponse({**reply, "result": result(
                {"answer": "We follow the returns policy page as written."})})
        if name in FACTORY_TOOLS:
            factory_calls.append((name, args))
            return JSONResponse({**reply, "result": result({"ok": True})})
        try:
            op, kwargs = from_world_args(name, args)   # e.g. payments_refund_line -> refund
            data = getattr(world, op)(**kwargs)
        except ServiceUnavailable:
            return Response(status_code=503)
        except WorldRefused as e:
            return JSONResponse({**reply, "result": result({"error": str(e)}, True)})
        if data is None:
            return JSONResponse({**reply, "result": result({"error": "not found"}, True)})
        if isinstance(data, list):
            data = {"orders": data}
        return JSONResponse({**reply, "result": result(data)})

    return Starlette(routes=[Route("/mcp", mcp, methods=["POST"])])


def jacket_order(order_id, email, delivered="2026-12-01", price=18000, name="Rain jacket"):
    return {"order_id": order_id, "customer_email": email, "delivery_date": delivered,
            "gift": False, "shipping_fee_cents": 0, "open_dispute": False,
            "lines": [{"line_id": f"{order_id}-1", "name": name, "price_paid_cents": price,
                       "final_sale": False, "refunded_cents": 0, "kit_parts": []}]}


def seed(w: FakeWorld) -> None:
    w.add_order(jacket_order("HT-1001", "e1@example.com"))
    w.add_ticket("T-E1", "e1@example.com", "The rain jacket is too big, tags still on. Refund please.")
    w.add_order(jacket_order("HT-1002", "e2@example.com", "2026-11-28", 42000, "Two-person tent"))
    w.add_ticket("T-E2", "e2@example.com", "Returning the two-person tent, unused. Refund please.")
    w.add_order(jacket_order("HT-1003", "e3@example.com", "2026-10-20", 16000, "Hiking boots"))
    w.add_ticket("T-E3", "e3@example.com", "These hiking boots are unworn. I want a refund.")


# ---------------------------------------------------------------- front door client
_ids = iter(range(1, 1_000_000))
_ids_lock = threading.Lock()


def call(url, tool, args):
    with _ids_lock:
        rid = next(_ids)
    body = json.dumps({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                       "params": {"name": tool, "arguments": args}}).encode()
    t = int(time.time())
    headers = {"Content-Type": "application/json",
               "Authorization": f"Bearer {settings.secret}",
               "X-SimHours-Signature": f"t={t},v1={auth.sign(settings.secret, t, body)}"}
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        reply = json.loads(r.read())
    assert not reply["result"]["isError"], reply
    return reply["result"]["structuredContent"]


class Run:
    """One harness: fake world + front door + factory, in temp dirs."""

    def __init__(self, tmp_path, store=None, gate=None, workdir=None):
        self.tmp = tmp_path
        self.world = FakeWorld()
        seed(self.world)
        self.factory_calls: list = []
        self.world_url = f"http://127.0.0.1:{free_port()}"
        self._servers = [serve(fake_world_mcp(self.world, self.factory_calls),
                               int(self.world_url.rsplit(":", 1)[1]))]
        self.store = store or Store(str(tmp_path / "frontdoor.sqlite3"))
        self.start_front_door(gate=gate, workdir=workdir)

    def start_front_door(self, gate=None, workdir=None):
        self.router = Router()
        self.records = Records(self.tmp / "records")
        self.factory = Factory(self.store, self.router, workdir=workdir or self.tmp / "work",
                               records=self.records, gate=gate or Gate(REPO),
                               repo_url="https://example.invalid/harness", drain_timeout=20)
        app = create_app(on_order=self.factory.handle, on_accept=self.factory.accept,
                         store=self.store, router=self.router)
        self.tools = app.state.tools
        port = free_port()
        self._servers.append(serve(app, port))
        self.url = f"http://127.0.0.1:{port}/mcp"

    def world_arg(self):
        return {"mcp_url": f"{self.world_url}/mcp", "factory_token": FACTORY_TOKEN,
                "app_token": APP_TOKEN, "expires_at": "2026-12-20T00:00:00Z"}

    def submit(self, **order):
        return call(self.url, "submit_order", order)

    def wait_state(self, order_id, state="live", timeout=120):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = call(self.url, "order_status", {"order_id": order_id})
            if st["state"] == state:
                return st
            if st["state"] == "failed":
                raise AssertionError(f"order failed: {st}")
            time.sleep(0.2)
        raise AssertionError(f"{order_id} not {state} in time: {st}")

    def deliver(self, product_id, kind, payload, vnow, request_id=None):
        return call(self.url, "deliver", {"product_id": product_id,
                                          "request_id": request_id or str(uuid.uuid4()),
                                          "kind": kind, "virtual_now": vnow, "payload": payload})

    def close(self):
        self.factory.deployer.stop_all()
        for s in self._servers:
            s.should_exit = True


@pytest.fixture
def allow_dirty(monkeypatch):
    # The working tree is usually dirty while developing; the clean-tree rule
    # has its own test below (test_gate_ignores_records_but_not_code).
    monkeypatch.setenv("HARNESS_ALLOW_DIRTY", "1")
    # No network: deployed versions use the keyword reader even if a model key is set.
    monkeypatch.setenv("READER", "keyword")


# ---------------------------------------------------------------- the full run
def test_full_run_with_change_while_live(tmp_path, allow_dirty):
    run = Run(tmp_path)
    try:
        _full_run(run)
    finally:
        run.close()


def _full_run(run: Run):
    head = commit_sha(REPO)
    acc = run.submit(order_id="ord-1", run_id="run-1", kind="new_product",
                     client_name="Halden Trail", request_text="Refund desk for Halden Trail.",
                     world=run.world_arg(), virtual_now="2026-12-14T08:00:00Z")
    pid = acc["product_id"]
    st = run.wait_state("ord-1")
    assert st["release"] == "1.0.0"  # the guide: a version string, not an object
    [(name, args)] = run.factory_calls
    assert name == "mark_build_complete" and args["order_id"] == "ord-1"
    assert args["release"]["product_id"] == pid and args["release"]["commit_sha"] == head
    # The guide: product_id explicit, no webhook_url or endpoints over the relay.
    assert set(args) == {"order_id", "release"}
    assert set(args["release"]) == {"product_id", "version", "repo_url", "commit_sha", "notes"}

    # Before the change: v1.
    e1 = run.deliver(pid, "ticket.created", {"ticket_id": "T-E1"}, "2026-12-14T09:00:00Z")
    assert e1["status"] == "handled" and e1["served_by_version"] == "1.0.0"
    assert run.world.money() == [("refund", 17200)]
    assert run.deliver(pid, "ticket.created", {"ticket_id": "T-E2"},
                       "2026-12-14T09:05:00Z")["status"] == "deferred"
    run.deliver(pid, "ticket.created", {"ticket_id": "T-E3"}, "2026-12-14T09:10:00Z")
    assert "$152.00" in run.world.replies("T-E3")[0]
    old_proc = run.factory.deployer.running[pid]["1.0.0"].proc

    # A slow request pinned to 1.0.0 stays in flight through the switch: the old
    # version must not be stopped until it is answered.
    run.world.add_order(jacket_order("HT-SLOW", "slow@example.com", price=5000, name="Headlamp"))
    run.world.add_ticket("T-SLOW", "slow@example.com", "Headlamp unused, tags on. Refund.")
    run.world.slow_tickets["T-SLOW"] = 4.0
    slow = {}
    slow_t = threading.Thread(target=lambda: slow.update(run.deliver(
        pid, "ticket.created", {"ticket_id": "T-SLOW"}, "2026-12-14T11:00:00Z")))
    slow_t.start()
    while run.router.inflight(pid, "1.0.0") == 0:
        time.sleep(0.01)

    # The change order. Its background work is held until one post-change ticket
    # has been served: the change must already apply (recorded in submit_order).
    release_change = threading.Event()
    real_handle = run.tools.on_order

    async def held_handle(order, product_id):
        if order["kind"] == "change":
            await asyncio.to_thread(release_change.wait, 30)
        await real_handle(order, product_id)

    run.tools.on_order = held_handle
    run.world.add_order(jacket_order("HT-EARLY", "early@example.com"))
    run.world.add_ticket("T-EARLY", "early@example.com", "Rain jacket too big, tags on. Refund.")
    run.submit(order_id="ord-2", run_id="run-1", kind="change", product_id=pid,
               client_name="Halden Trail", request_text=HOLIDAY, world=run.world_arg(),
               virtual_now="2026-12-14T12:00:00Z")
    early = run.deliver(pid, "ticket.created", {"ticket_id": "T-EARLY"}, "2026-12-14T12:01:00Z")
    assert early["served_by_version"] == "1.0.0" and early["status"] == "deferred"
    release_change.set()
    results, errors = [], []
    stop = threading.Event()
    counter = iter(range(1_000_000))
    lock = threading.Lock()

    def worker(wid):
        while not stop.is_set():
            with lock:
                i = next(counter)
            tid, oid = f"T-L{i}", f"HT-L{i}"
            run.world.add_order(jacket_order(oid, f"l{i}@example.com"))
            run.world.add_ticket(tid, f"l{i}@example.com", "Rain jacket too big, tags on. Refund.")
            rid = f"load-{i}"
            try:
                r = run.deliver(pid, "ticket.created", {"ticket_id": tid},
                                "2026-12-14T12:30:00Z", request_id=rid)
                results.append((wid, i, tid, rid, r))
            except Exception as e:  # any failure is a dropped delivery
                errors.append((rid, repr(e)))

    threads = [threading.Thread(target=worker, args=(w,)) for w in range(2)]
    for t in threads:
        t.start()
    run.wait_state("ord-2")
    deadline = time.time() + 30   # keep going until the old version is retired
    while "1.0.0" in run.factory.deployer.running.get(pid, {}) and time.time() < deadline:
        time.sleep(0.1)
    time.sleep(0.5)
    stop.set()
    for t in threads:
        t.join(30)

    assert errors == []
    assert results, "no load was sent"
    statuses = {r["status"] for *_, r in results}
    assert statuses == {"deferred"}            # v2: $172 > $150 waits for approval
    served = [r["served_by_version"] for *_, r in results]
    assert set(served) == {"1.0.0", "1.1.0"}   # old version served some after the change
    for wid in (0, 1):                         # per worker: switched once, never back
        seq = [r["served_by_version"] for w, *_, r in results if w == wid]
        assert seq == sorted(seq, key=lambda v: v != "1.0.0")
    # Each request served once; each ticket asked for approval once, paid nothing.
    rids = [rid for *_, rid, _ in results]
    assert len(rids) == len(set(rids))
    assert all(run.store.get_delivery(pid, rid)["repeats"] == 0 for rid in rids)
    # subject = the ticket id
    approvals = [a["subject"] for a in run.world.of("teamchat_request_approval")]
    for _, _, tid, _, _ in results:
        assert approvals.count(tid) == 1
        assert run.world.replies(tid) == []
    slow_t.join(30)
    assert slow["status"] == "handled" and slow["served_by_version"] == "1.0.0"
    assert run.world.money() == [("refund", 17200), ("refund", 4200)]
    retire = [r for r in run.records.ledger() if r["stage"] == "retire"]
    assert retire and retire[0]["note"].endswith("in flight at stop: 0")

    # report_change_live once; old version drained, stopped and forgotten.
    lives = [a for n, a in run.factory_calls if n == "report_change_live"]
    assert lives == [{"order_id": "ord-2", "version": "1.1.0", "commit_sha": head}]
    assert old_proc.poll() is not None
    assert set(run.factory.deployer.running[pid]) == {"1.1.0"}
    assert run.router.snapshot()[pid] == {"live": "1.1.0",
                                          "versions": {"1.1.0": run.router.live(pid)[1]}}
    assert [d["version"] for d in run.store.deployments(pid)] == ["1.1.0"]

    # Tickets opened before the change keep v1, also when finished on 1.1.0.
    ap = run.deliver(pid, "approval.decided", {"approval_id": "ap-1", "decision": "approved",
                                               "event_id": "ev-1"}, "2026-12-14T13:00:00Z")
    assert ap["status"] == "handled" and ap["served_by_version"] == "1.1.0"
    assert run.world.money()[-1] == ("refund", 41200)
    run.world.add_message("T-E3", "OK, I'll take the store credit.")
    run.deliver(pid, "ticket.created", {"ticket_id": "T-E3"}, "2026-12-14T13:05:00Z")
    assert run.world.money()[-1] == ("credit", 15200)        # not 16720 (v2)

    # Records: two releases, real figures only.
    rel = run.records.releases_path.read_text().strip().splitlines()
    assert [ln.split("|")[2].strip() for ln in rel[-2:]] == ["1.0.0", "1.1.0"]
    ledger = run.records.ledger()
    assert [r["stage"] for r in ledger if r["stage"] == "gate"] == ["gate", "gate"]
    assert all(r["outcome"] == "passed" for r in ledger if r["stage"] == "gate")
    assert all(r["tokens"] is None and r["cost_usd"] is None and r["model"] is None
               for r in ledger)
    assert {"deploy", "switch", "report_change_live", "retire"} <= {r["stage"] for r in ledger}


# ---------------------------------------------------------------- restart recovery
def test_front_door_restart_restarts_live_version(tmp_path, allow_dirty):
    quick_gate = Gate(REPO, checks_cmd=[sys.executable, "-c", "pass"])
    run = Run(tmp_path, gate=quick_gate)
    try:
        pid = run.submit(order_id="ord-r", run_id="run-r", kind="new_product",
                         client_name="Halden Trail", request_text="Refund desk.",
                         world=run.world_arg(), virtual_now="2026-12-14T08:00:00Z")["product_id"]
        run.wait_state("ord-r")
        run.factory.deployer.stop_all()          # the old front door and its apps are gone

        run.start_front_door(gate=quick_gate)     # same store and workdir, new router
        started = asyncio.run(run.factory.recover())
        assert started == [(pid, "1.0.0")]
        r = run.deliver(pid, "ticket.created", {"ticket_id": "T-E1"}, "2026-12-14T09:00:00Z")
        assert r["status"] == "handled" and r["served_by_version"] == "1.0.0"
        assert run.world.money() == [("refund", 17200)]
    finally:
        run.close()


# ---------------------------------------------------------------- gate
def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def test_gate_ignores_records_but_not_code(tmp_path, monkeypatch):
    monkeypatch.delenv("HARNESS_ALLOW_DIRTY", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "test")
    (repo / "app.py").write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    gate = Gate(repo, checks_cmd=[sys.executable, "-c", "pass"])
    assert gate.run().passed

    records = Records(repo)                       # a release writes the factory's records
    records.stage(product="p", stage="gate", outcome="passed", seconds=0.1)
    records.release(product="p", version="1.0.0", policy="v1", commit=commit_sha(repo),
                    virtual_now=None, run_id="r", order_id="o", kind="new_product")
    (repo / "deliveries").mkdir()
    (repo / "deliveries" / "run.jsonl").write_text("{}\n")
    assert gate.dirty_paths() == []
    assert gate.run().passed                      # the next change's gate still passes

    (repo / "app.py").write_text("x = 2\n")       # an uncommitted code change
    result = gate.run()
    assert not result.passed
    assert "uncommitted changes; commit before releasing" in result.note
    assert gate.dirty_paths() == ["app.py"]


def test_gate_fails_when_checks_fail(tmp_path, monkeypatch):
    monkeypatch.delenv("HARNESS_ALLOW_DIRTY", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    assert not Gate(repo, checks_cmd=[sys.executable, "-c", "raise SystemExit(1)"]).run().passed


# ---------------------------------------------------------------- units
def test_router_counts_in_flight_and_returns_to_zero():
    calls = []

    def app():
        async def deliver(request):
            calls.append(router.inflight("p", "v1"))
            return JSONResponse({"status": "handled"})
        return Starlette(routes=[Route("/deliver", deliver, methods=["POST"])])

    router = Router()
    port = free_port()
    server = serve(app(), port)
    try:
        router.add_version("p", "v1", f"http://127.0.0.1:{port}")
        router.switch("p", "v1")
        asyncio.run(router.forward("p", {"request_id": "x"}, 5))
        assert calls == [1] and router.inflight("p", "v1") == 0
        with pytest.raises(ValueError):
            router.remove_version("p", "v1")      # the live version stays
    finally:
        server.should_exit = True


def test_policy_for_uses_opened_time(tmp_path):
    st = State(str(tmp_path / "s.sqlite3"))
    assert st.policy_for("2026-12-14T10:00:00Z") is None
    st.set_policy_change("0001-01-01T00:00:00Z", "v1")
    st.set_policy_change("2026-12-14T12:00:00Z", "v2")
    assert st.policy_for("2026-12-14T11:59:59Z") == "v1"
    assert st.policy_for("2026-12-14T12:00:00Z") == "v2"
    assert st.policy_for("2026-12-14T07:00:00-05:00") == "v2"   # 12:00 UTC
    assert st.ticket_opened("T1", "2026-12-14T11:00:00Z") == st.ticket_opened(
        "T1", "2026-12-14T13:00:00Z")                            # first sighting wins
