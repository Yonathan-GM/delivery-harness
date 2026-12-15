"""End-to-end tests of the front door over real HTTP (no Sim Hours needed)."""
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

SECRET = "test-secret"
os.environ["SIMHOURS_SECRET"] = SECRET
os.environ["SIMHOURS_SIGNING_SECRET"] = SECRET
os.environ["DELIVER_DEADLINE"] = "20"

from frontdoor import auth  # noqa: E402
from frontdoor.app import create_app  # noqa: E402
from frontdoor.router import Router  # noqa: E402
from frontdoor.store import Store  # noqa: E402


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def serve(app, port):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            return server
        time.sleep(0.05)
    raise RuntimeError("server did not start")


def fake_app_version(name: str, calls: list):
    async def deliver(request):
        body = await request.json()
        calls.append((name, body["request_id"]))
        time.sleep(0.3)  # slow enough for concurrent repeats to overlap
        return JSONResponse({"status": "handled", "summary": f"{name} handled {body['request_id']}"})

    async def health(_):
        return JSONResponse({"ok": True})

    return Starlette(routes=[Route("/deliver", deliver, methods=["POST"]), Route("/health", health)])


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    calls: list = []
    v1_port, v2_port, fd_port = free_port(), free_port(), free_port()
    serve(fake_app_version("v1", calls), v1_port)
    serve(fake_app_version("v2", calls), v2_port)
    router = Router()
    store = Store(str(tmp_path_factory.mktemp("w") / "fd.sqlite3"))
    orders = []

    async def on_order(order, product_id):
        orders.append((order["order_id"], product_id))

    app = create_app(on_order=on_order, store=store, router=router, secret=SECRET)
    serve(app, fd_port)
    return {"url": f"http://127.0.0.1:{fd_port}/mcp", "router": router, "calls": calls,
            "orders": orders, "v1": f"http://127.0.0.1:{v1_port}",
            "v2": f"http://127.0.0.1:{v2_port}"}


_ids = iter(range(1, 10_000))


def rpc(url, method, params=None, secret=SECRET, t=None, raw_override=None):
    body = json.dumps({"jsonrpc": "2.0", "id": next(_ids), "method": method,
                       "params": params or {}}).encode()
    t = int(time.time()) if t is None else t
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "Authorization": f"Bearer {secret}",
               "X-SimHours-Signature": f"t={t},v1={auth.sign(secret, t, body)}"}
    req = urllib.request.Request(url, data=raw_override or body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, None


def call(url, tool, args=None):
    status, reply = rpc(url, "tools/call", {"name": tool, "arguments": args or {}})
    assert status == 200, status
    return reply["result"]["structuredContent"], reply["result"]["isError"]


# ---- protocol & auth ---------------------------------------------------
def test_initialize_and_list(env):
    status, reply = rpc(env["url"], "initialize", {"protocolVersion": "2025-06-18"})
    assert status == 200 and reply["result"]["protocolVersion"] == "2025-06-18"
    _, reply = rpc(env["url"], "tools/list")
    assert {t["name"] for t in reply["result"]["tools"]} == {
        "describe", "submit_order", "order_status", "deliver"}


def test_describe(env):
    data, err = call(env["url"], "describe")
    assert not err and data["contract_version"] == "1"


def test_wrong_secret_refused(env):
    assert rpc(env["url"], "ping", secret="wrong")[0] == 401


def test_stale_signature_refused(env):
    assert rpc(env["url"], "ping", t=int(time.time()) - 3600)[0] == 401


def test_tampered_body_refused(env):
    tampered = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
    assert rpc(env["url"], "ping", raw_override=tampered)[0] == 401


# ---- orders --------------------------------------------------------------
def test_submit_order_is_idempotent(env):
    order = {"order_id": "o-1", "run_id": "r-1", "kind": "new_product",
             "client_name": "Halden Trail", "request_text": "refund desk"}
    a, _ = call(env["url"], "submit_order", order)
    b, _ = call(env["url"], "submit_order", order)
    assert a["accepted"] and a["product_id"] == b["product_id"]
    time.sleep(0.2)
    assert [o for o in env["orders"] if o[0] == "o-1"] == [("o-1", a["product_id"])]
    status, _ = call(env["url"], "order_status", {"order_id": "o-1"})
    assert status["state"] == "queued"


def test_bad_order_is_tool_error(env):
    data, err = call(env["url"], "submit_order", {"order_id": "o-2", "kind": "nonsense"})
    assert err and "kind" in data["error"]


# ---- deliveries ------------------------------------------------------------
def test_deliver_without_live_version_is_rejected_not_stored(env):
    data, _ = call(env["url"], "deliver", {"product_id": "p", "request_id": "early"})
    assert data["status"] == "rejected"
    env["router"].add_version("p", "v1", env["v1"])
    env["router"].switch("p", "v1")
    data, _ = call(env["url"], "deliver", {"product_id": "p", "request_id": "early"})
    assert data["status"] == "handled"  # the retry got through once live


def test_repeat_returns_first_result_and_calls_app_once(env):
    args = {"product_id": "p", "request_id": "r-repeat", "kind": "ticket.created", "payload": {}}
    first, _ = call(env["url"], "deliver", args)
    second, _ = call(env["url"], "deliver", args)
    assert first == second and first["served_by_version"] == "v1"
    assert [c for c in env["calls"] if c[1] == "r-repeat"] == [("v1", "r-repeat")]


def test_concurrent_repeats_call_app_once(env):
    args = {"product_id": "p", "request_id": "r-burst", "kind": "ticket.created"}
    with ThreadPoolExecutor(5) as pool:
        results = list(pool.map(lambda _: call(env["url"], "deliver", args)[0], range(5)))
    assert all(r == results[0] for r in results)
    assert len([c for c in env["calls"] if c[1] == "r-burst"]) == 1


def test_switch_routes_new_requests_and_keeps_old_answers(env):
    env["router"].add_version("p", "v2", env["v2"])
    env["router"].switch("p", "v2")
    new, _ = call(env["url"], "deliver", {"product_id": "p", "request_id": "after-switch"})
    old, _ = call(env["url"], "deliver", {"product_id": "p", "request_id": "r-repeat"})
    assert new["served_by_version"] == "v2"
    assert old["served_by_version"] == "v1"  # a repeat never re-runs on the new version
