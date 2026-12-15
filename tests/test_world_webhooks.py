"""World webhooks ({"type", "timestamp", "data"}) and the approval backup poll.

- the desk: approval.decided (deduped on approval_id, reordering kept), refund.settled
  recorded, pending approvals checked with teamchat_get_approval after 25 virtual min;
- the front door: one handling per webhook-id, over the relay and over a signed
  POST /hooks/{run_id}; a webhook that cannot be handled yet is not stored;
- end to end: a real app version gets approval.decided as a world webhook.
"""
import asyncio
import base64
import json
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest

from apps.halden.policy import V1
from apps.halden.reader import KeywordReader
from apps.halden.service import Desk
from apps.halden.state import State
from apps.halden.world import FakeWorld
from frontdoor import auth
from frontdoor.app import create_app
from frontdoor.relay import Relay, RelayClient
from frontdoor.router import Router
from frontdoor.store import Store
from frontdoor.tools import WebhookRetryLater
from tests.test_factory_run import Run, allow_dirty  # noqa: F401  (fixture)
from tests.test_frontdoor import fake_app_version, free_port, serve
from tests.test_relay import RELAY_KEY, FakeRelay

HOOK_SECRET = "whsec_" + base64.b64encode(b"world-webhook-secret-for-tests!!").decode()


# ---- the desk ---------------------------------------------------------------------------
@pytest.fixture
def desk(tmp_path):
    w = FakeWorld()
    w.add_order({"order_id": "HT-1002", "customer_email": "e2@example.com",
                 "delivered_on": "2026-11-28", "gift": False, "dispute_open": False,
                 "lines": [{"line_id": "HT-1002-1", "name": "Two-person tent", "paid": 42000}]})
    w.add_ticket("T-E2", "e2@example.com", "Returning the two-person tent, unused. Refund please.")
    w.add_order({"order_id": "HT-1003", "customer_email": "e3@example.com",
                 "delivered_on": "2026-11-28", "gift": False, "dispute_open": False,
                 "lines": [{"line_id": "HT-1003-1", "name": "Down sleeping bag", "paid": 30000}]})
    w.add_ticket("T-E3", "e3@example.com", "The down sleeping bag is unused. Refund please.")
    return Desk(w, State(str(tmp_path / "s.db")), V1, KeywordReader(), "1.0.0"), w


def ticket(d, tid, order_id, vnow):
    return d.handle({"kind": "ticket.created", "virtual_now": vnow,
                     "payload": {"ticket_id": tid, "order_id": order_id}})


def decided(d, aid, decision="approved", webhook_id="wh-1", vnow="2026-12-14T09:20:00Z"):
    return d.handle({"kind": "approval.decided", "virtual_now": vnow, "webhook_id": webhook_id,
                     "payload": {"approval_id": aid, "subject": "refund", "amount": 41200,
                                 "decision": decision, "by": "rosa"}})


def test_approval_webhook_pays_once_whatever_the_duplicates(desk):
    d, w = desk
    assert ticket(d, "T-E2", "HT-1002", "2026-12-14T09:00:00Z")["status"] == "deferred"
    assert w.money() == []
    assert decided(d, "ap-1", webhook_id="wh-1")["status"] == "handled"
    decided(d, "ap-1", webhook_id="wh-2")             # the world's duplicate, new webhook-id
    decided(d, "ap-1", decision="rejected", webhook_id="wh-3")  # a late, contradicting one
    assert w.money() == [("refund", 41200)] and w.statuses["T-E2"] == "solved"


def test_decision_before_the_request_is_kept_and_applied(desk):
    d, w = desk
    out = decided(d, "ap-1", webhook_id="wh-early")   # overtook the ticket
    assert "not seen yet" in out["summary"] and w.money() == []
    out = ticket(d, "T-E2", "HT-1002", "2026-12-14T09:00:00Z")
    assert out["status"] == "handled" and w.money() == [("refund", 41200)]


def test_refund_settled_is_recorded_once(desk):
    d, _ = desk
    body = {"kind": "refund.settled", "virtual_now": "2026-12-14T09:50:00Z", "webhook_id": "wh-s",
            "payload": {"refund_id": "rf-1", "order_id": "HT-1002", "amount": 41200,
                        "status": "settled"}}
    assert d.handle(body)["summary"] == "refund rf-1 settled"
    assert d.handle({**body, "webhook_id": "wh-s2"})["summary"].endswith("(already recorded)")
    [row] = d.state.settlements()
    assert (row["refund_id"], row["order_id"], row["amount_cents"]) == ("rf-1", "HT-1002", 41200)


def test_backup_poll_after_25_virtual_minutes(desk):
    d, w = desk
    ticket(d, "T-E2", "HT-1002", "2026-12-14T09:00:00Z")    # ap-1
    ticket(d, "T-E3", "HT-1003", "2026-12-14T09:10:00Z")    # ap-2
    w.decide("ap-1", "approved")
    w.decide("ap-2", "approved")
    assert d.check_stale_approvals("2026-12-14T09:24:00Z") == []        # too early
    assert "teamchat_get_approval" not in w.calls
    [res] = d.check_stale_approvals("2026-12-14T09:25:00Z")             # ap-1 only
    assert "ap-1 approved" in res["summary"] and w.money() == [("refund", 41200)]
    assert w.calls.count("teamchat_get_approval") == 1
    decided(d, "ap-1", webhook_id="wh-late")      # the webhook still comes: nothing more
    assert w.money() == [("refund", 41200)]
    assert d.check_stale_approvals("2026-12-14T09:40:00Z")[0]["summary"].startswith(
        "approval ap-2 approved")
    assert w.money() == [("refund", 41200), ("refund", 29200)]  # $300 less the $8 label


def test_backup_poll_leaves_pending_ones_pending(desk):
    d, w = desk
    ticket(d, "T-E2", "HT-1002", "2026-12-14T09:00:00Z")
    assert d.check_stale_approvals("2026-12-14T10:00:00Z") == []        # still pending
    assert w.money() == [] and d.state.get_approval("ap-1")["state"] == "pending"


# ---- the front door ---------------------------------------------------------------------------
def envelope(kind="approval.decided", **data):
    return {"type": kind, "timestamp": "2026-12-14T09:20:00Z",
            "data": data or {"approval_id": "ap-1", "decision": "approved"}}


@pytest.fixture(scope="module")
def fd(tmp_path_factory):
    calls: list = []
    app_port, fd_port, relay_port = free_port(), free_port(), free_port()
    serve(fake_app_version("v1", calls), app_port)
    router = Router()
    store = Store(str(tmp_path_factory.mktemp("wh") / "fd.sqlite3"))
    app = create_app(store=store, router=router, secret="unused")
    serve(app, fd_port)
    tools = app.state.tools
    asyncio.run(tools.submit_order({"order_id": "o-wh", "run_id": "run-wh", "kind": "new_product",
                                    "client_name": "Halden Trail",
                                    "world": {"webhook_secret": HOOK_SECRET}}))
    product = store.get_order("o-wh")["product_id"]
    fake = FakeRelay()
    serve(fake.asgi(), relay_port)
    relay = Relay(RelayClient(f"http://127.0.0.1:{relay_port}/api/mcp/relay", RELAY_KEY), app,
                  wait_s=0.3)
    loop = asyncio.new_event_loop()
    box = {}

    def run():
        asyncio.set_event_loop(loop)
        box["task"] = loop.create_task(relay.run())
        try:
            loop.run_until_complete(box["task"])
        except asyncio.CancelledError:
            pass

    threading.Thread(target=run, daemon=True).start()
    yield {"tools": tools, "router": router, "calls": calls, "product": product, "fake": fake,
           "app_url": f"http://127.0.0.1:{app_port}", "hooks": f"http://127.0.0.1:{fd_port}/hooks"}
    loop.call_soon_threadsafe(box["task"].cancel)


def hook_calls(fd, webhook_id):
    return [c for c in fd["calls"] if c[1] == f"webhook:{webhook_id}"]


def test_not_live_yet_is_not_stored_then_handled(fd):
    tools = fd["tools"]
    with pytest.raises(WebhookRetryLater):
        asyncio.run(tools.world_webhook("run-wh", "wh-first", envelope()))
    fd["router"].add_version(fd["product"], "v1", fd["app_url"])
    fd["router"].switch(fd["product"], "v1")
    out = asyncio.run(tools.world_webhook("run-wh", "wh-first", envelope()))
    assert out["status"] == "handled" and len(hook_calls(fd, "wh-first")) == 1


def test_repeated_webhook_id_reaches_the_app_once(fd):
    tools = fd["tools"]

    async def burst():
        return await asyncio.gather(*[tools.world_webhook("run-wh", "wh-dup", envelope())
                                      for _ in range(4)])
    first, *rest = asyncio.run(burst())
    again = asyncio.run(tools.world_webhook("run-wh", "wh-dup", envelope()))
    assert all(r == first for r in rest + [again])
    assert len(hook_calls(fd, "wh-dup")) == 1


def test_unknown_run_and_unused_types_are_acknowledged_not_sent(fd):
    tools = fd["tools"]
    assert asyncio.run(tools.world_webhook("no-such-run", "wh-x", envelope())) == {
        "status": "ignored"}
    assert asyncio.run(tools.world_webhook("run-wh", "wh-y", envelope("order.updated"))) == {
        "status": "ignored"}
    assert hook_calls(fd, "wh-x") == hook_calls(fd, "wh-y") == []


def test_relay_webhook_item_goes_to_the_app_once(fd):
    fake = fd["fake"]
    deadline = datetime.fromtimestamp(time.time() + 15, timezone.utc).isoformat()
    item = {"message_id": "m-wh-1", "run_id": "run-wh", "kind": "webhook",
            "type": "approval.decided", "webhook_id": "wh-relay",
            "body": envelope(), "deadline": deadline}
    fake.push(item)
    fake.push({**item, "message_id": "m-wh-2"})   # same webhook, new relay message
    replies = fake.wait_reply("m-wh-1") + fake.wait_reply("m-wh-2")
    assert [r["output"] for r in replies] == [{}, {}]
    assert len(hook_calls(fd, "wh-relay")) == 1


def post_hook(fd, run_id, body: bytes, webhook_id, secret=HOOK_SECRET, ts=None):
    ts = int(time.time()) if ts is None else ts
    req = urllib.request.Request(f"{fd['hooks']}/{run_id}", data=body, headers={
        "Content-Type": "application/json", "webhook-id": webhook_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": auth.sign_webhook(secret, webhook_id, ts, body)})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, None


def test_http_hook_is_signed_with_the_runs_webhook_secret(fd):
    body = json.dumps(envelope()).encode()
    assert post_hook(fd, "run-wh", body, "wh-http", secret="whsec_" + "A" * 44)[0] == 401
    assert post_hook(fd, "run-wh", body, "wh-http", ts=int(time.time()) - 3600)[0] == 401
    assert post_hook(fd, "no-such-run", body, "wh-http")[0] == 404
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda _: post_hook(fd, "run-wh", body, "wh-http"), range(3)))
    assert all(r == results[0] for r in results) and results[0][0] == 200
    assert len(hook_calls(fd, "wh-http")) == 1


# ---- end to end: a real app version ----------------------------------------------------------
def test_end_to_end_approval_by_world_webhook(tmp_path, allow_dirty):  # noqa: F811
    run = Run(tmp_path)
    try:
        world = {**run.world_arg(), "webhook_secret": HOOK_SECRET}
        acc = run.submit(order_id="ord-wh", run_id="run-e2e", kind="new_product",
                         client_name="Halden Trail", request_text="Refund desk for Halden Trail.",
                         world=world, virtual_now="2026-12-14T08:00:00Z")
        pid = acc["product_id"]
        run.wait_state("ord-wh")
        out = run.deliver(pid, "ticket.created", {"ticket_id": "T-E2", "order_id": "HT-1002"},
                          "2026-12-14T09:00:00Z")
        assert out["status"] == "deferred"
        [ap] = run.world.of("teamchat_request_approval")
        assert ap["channel"] == "refund-approvals" and ap["subject"] == "T-E2"
        assert "R10" in ap["reason"] and ap["amount_cents"] == 41200
        hooks = run.url.replace("/mcp", "/hooks")
        body = json.dumps({"type": "approval.decided", "timestamp": "2026-12-14T09:20:00Z",
                           "data": {"approval_id": "ap-1", "subject": ap["subject"],
                                    "amount": 41200, "decision": "approved",
                                    "by": "rosa"}}).encode()
        for wid in ("wh-a", "wh-a", "wh-b"):     # a retry, then the world's duplicate
            ts = int(time.time())
            req = urllib.request.Request(f"{hooks}/run-e2e", data=body, headers={
                "Content-Type": "application/json", "webhook-id": wid,
                "webhook-timestamp": str(ts),
                "webhook-signature": auth.sign_webhook(HOOK_SECRET, wid, ts, body)})
            with urllib.request.urlopen(req, timeout=30) as r:
                assert r.status == 200
        assert run.world.money() == [("refund", 41200)]
        assert run.world.statuses["T-E2"] == "solved"
    finally:
        run.close()
