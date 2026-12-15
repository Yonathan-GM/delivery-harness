"""Relay transport against a fake Sim Hours relay (an MCP server with the real tool names)."""
import asyncio
import json
import os
import queue
import socket
import threading
import time
from datetime import datetime, timezone

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

os.environ.setdefault("SIMHOURS_SECRET", "test-secret")
os.environ.setdefault("SIMHOURS_SIGNING_SECRET", "test-secret")

from frontdoor.app import create_app  # noqa: E402
from frontdoor.relay import Relay, RelayClient, parse_deadline  # noqa: E402
from frontdoor.router import Router  # noqa: E402
from frontdoor.store import Store  # noqa: E402
from tests.test_frontdoor import fake_app_version, free_port, serve  # noqa: E402

RELAY_KEY = "relay-test-key"


class FakeRelay:
    """Holds the inbox and what the front door sent back. Thread-safe."""

    def __init__(self):
        self.inbox: queue.Queue = queue.Queue()
        self.acks: list[str] = []
        self.replies: list[dict] = []  # {"message_id", "output"|"error", "at", "status"}
        self.auth_failures = 0
        self.lock = threading.Lock()

    def push(self, item: dict) -> None:
        self.inbox.put(item)

    def replies_for(self, mid: str) -> list[dict]:
        with self.lock:
            return [r for r in self.replies if r["message_id"] == mid]

    def wait_reply(self, mid: str, n: int = 1, timeout: float = 15.0) -> list[dict]:
        end = time.time() + timeout
        while time.time() < end:
            got = self.replies_for(mid)
            if len(got) >= n:
                return got
            time.sleep(0.02)
        raise AssertionError(f"no reply for {mid}: {self.replies}")

    def asgi(self) -> Starlette:
        async def mcp(request: Request) -> Response:
            if request.headers.get("authorization") != f"Bearer {RELAY_KEY}":
                self.auth_failures += 1
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            msg = await request.json()
            if "id" not in msg:
                return Response(status_code=202)
            method, params = msg["method"], msg.get("params") or {}
            if method == "initialize":
                result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                          "serverInfo": {"name": "fake-relay", "version": "0"}}
            elif method == "tools/call":
                data = await self.tool(params["name"], params.get("arguments") or {})
                result = {"content": [{"type": "text", "text": json.dumps(data)}],
                          "structuredContent": data, "isError": False}
            else:
                return JSONResponse({"jsonrpc": "2.0", "id": msg["id"],
                                     "error": {"code": -32601, "message": "no such method"}})
            return JSONResponse({"jsonrpc": "2.0", "id": msg["id"], "result": result})

        return Starlette(routes=[Route("/api/mcp/relay", mcp, methods=["POST"])])

    async def tool(self, name: str, args: dict) -> dict:
        if name == "endpoint_inbox_next":
            end = time.time() + float(args.get("wait_s", 20))
            while True:
                try:
                    return {"item": self.inbox.get_nowait()}
                except queue.Empty:
                    if time.time() >= end:
                        return {"item": None}
                    await asyncio.sleep(0.01)
        if name == "endpoint_inbox_ack":
            with self.lock:
                self.acks.append(args["message_id"])
            return {"ok": True}
        if name == "endpoint_reply":
            with self.lock:
                seen = any(r["message_id"] == args["message_id"] for r in self.replies)
                status = "duplicate" if seen else "accepted"
                self.replies.append({**args, "at": time.time(), "status": status})
            return {"status": status}
        raise AssertionError(f"unexpected tool {name}")


def slow_app(seconds: float, calls: list) -> Starlette:
    async def deliver(request):
        body = await request.json()
        calls.append(body["request_id"])
        await asyncio.sleep(seconds)
        return JSONResponse({"status": "handled", "summary": "slow"})

    return Starlette(routes=[Route("/deliver", deliver, methods=["POST"])])


def iso_in(seconds: float) -> str:
    return datetime.fromtimestamp(time.time() + seconds, timezone.utc).isoformat().replace(
        "+00:00", "Z")


@pytest.fixture(scope="module")
def relay_env(tmp_path_factory):
    fake = FakeRelay()
    relay_port = free_port()
    servers = {"relay": serve(fake.asgi(), relay_port)}

    calls: list = []
    slow_calls: list = []
    fast_port, slow_port = free_port(), free_port()
    serve(fake_app_version("v1", calls), fast_port)
    serve(slow_app(4.0, slow_calls), slow_port)
    router = Router()
    router.add_version("p", "v1", f"http://127.0.0.1:{fast_port}")
    router.switch("p", "v1")
    router.add_version("slow", "v1", f"http://127.0.0.1:{slow_port}")
    router.switch("slow", "v1")

    orders: list = []

    async def on_order(order, product_id):
        orders.append(order["order_id"])

    app = create_app(on_order=on_order, store=Store(str(tmp_path_factory.mktemp("r") / "fd.db")),
                     router=router, secret="unused-on-relay")
    runs = {"submit_order": 0, "deliver": 0, "describe": 0}
    for tool in runs:
        original = getattr(app.state.tools, tool)

        async def counted(args, _tool=tool, _original=original):
            runs[_tool] += 1
            return await _original(args)

        setattr(app.state.tools, tool, counted)

    client = RelayClient(f"http://127.0.0.1:{relay_port}/api/mcp/relay", RELAY_KEY, timeout=5)
    relay = Relay(client, app, wait_s=0.3, backoff_s=(0.1, 0.4))
    loop = asyncio.new_event_loop()
    task_box: dict = {}

    def run_loop():
        asyncio.set_event_loop(loop)
        task_box["task"] = loop.create_task(relay.run())
        try:
            loop.run_until_complete(task_box["task"])
        except asyncio.CancelledError:
            pass

    thread = threading.Thread(target=run_loop, daemon=True)
    thread.start()
    env = {"fake": fake, "relay": relay, "runs": runs, "orders": orders, "calls": calls,
           "slow_calls": slow_calls, "servers": servers, "relay_port": relay_port}
    yield env
    loop.call_soon_threadsafe(task_box["task"].cancel)
    thread.join(timeout=5)


# ---- tests --------------------------------------------------------------------------
def test_parse_deadline_formats():
    assert parse_deadline("2026-12-15T10:00:00Z") == datetime(
        2026, 12, 15, 10, tzinfo=timezone.utc).timestamp()
    assert parse_deadline(1_800_000_000) == 1_800_000_000
    assert parse_deadline(1_800_000_000_000) == 1_800_000_000
    assert 59 < parse_deadline(None, now=0) <= 60


def test_describe_answered(relay_env):
    fake = relay_env["fake"]
    fake.push({"message_id": "m-describe", "run_id": "r", "kind": "call", "tool": "describe",
               "args": {}, "deadline": iso_in(10)})
    [reply] = fake.wait_reply("m-describe")
    assert reply["output"]["contract_version"] == "1" and reply["status"] == "accepted"
    assert "m-describe" in fake.acks


def test_submit_order_dispatched_once_when_item_comes_twice(relay_env):
    fake = relay_env["fake"]
    item = {"message_id": "m-order", "run_id": "r", "kind": "call", "tool": "submit_order",
            "args": {"order_id": "relay-o-1", "kind": "new_product", "client_name": "Halden Trail",
                     "request_text": "refund desk"}, "deadline": iso_in(10)}
    fake.push(item)
    fake.push(dict(item))  # the same message again, while the first may still be running
    first, second = fake.wait_reply("m-order", n=2)
    fake.push(dict(item))  # and once more after it was answered
    third = fake.wait_reply("m-order", n=3)[2]
    assert first["output"]["accepted"] is True
    assert first["output"] == second["output"] == third["output"]
    assert relay_env["runs"]["submit_order"] == 1
    time.sleep(0.2)
    assert relay_env["orders"].count("relay-o-1") == 1


def test_deliver_answered_before_deadline_while_slow_item_runs(relay_env):
    fake = relay_env["fake"]
    fake.push({"message_id": "m-slow", "run_id": "r", "kind": "call", "tool": "deliver",
               "args": {"product_id": "slow", "request_id": "slow-1"}, "deadline": iso_in(12)})
    end = time.time() + 5
    while "slow-1" not in relay_env["slow_calls"]:  # the slow one is really running
        assert time.time() < end
        time.sleep(0.02)
    fast_deadline = time.time() + 3
    fake.push({"message_id": "m-fast", "run_id": "r", "kind": "call", "tool": "deliver",
               "args": {"product_id": "p", "request_id": "fast-1"},
               "deadline": iso_in(fast_deadline - time.time())})
    [fast] = fake.wait_reply("m-fast")
    assert fast["output"]["status"] == "handled" and fast["at"] < fast_deadline
    assert fake.replies_for("m-slow") == []  # still running when the fast one was answered
    [slow] = fake.wait_reply("m-slow")
    assert slow["output"]["status"] == "handled" and slow["at"] > fast["at"]


def test_reply_sent_before_deadline_even_if_work_is_slower(relay_env):
    fake = relay_env["fake"]
    deadline = time.time() + 3
    fake.push({"message_id": "m-late", "run_id": "r", "kind": "call", "tool": "deliver",
               "args": {"product_id": "slow", "request_id": "slow-2"},
               "deadline": iso_in(deadline - time.time())})
    [reply] = fake.wait_reply("m-late")
    assert reply["error"]["code"] == "deadline_exceeded" and reply["at"] < deadline


def test_webhook_and_probe_items(relay_env):
    fake = relay_env["fake"]
    fake.push({"message_id": "m-hook", "run_id": "r", "kind": "webhook", "type": "order.updated",
               "webhook_id": "wh-1", "body": {"x": 1}, "deadline": iso_in(10)})
    fake.push({"message_id": "m-probe", "run_id": "r", "kind": "probe",
               "request": {"method": "GET", "path": "/health"}, "deadline": iso_in(10)})
    assert fake.wait_reply("m-hook")[0]["output"] == {}
    probe = fake.wait_reply("m-probe")[0]["output"]
    assert probe["status"] == 200 and json.loads(probe["body"])["ok"] is True


def test_reconnects_after_relay_drops(relay_env):
    fake, relay = relay_env["fake"], relay_env["relay"]
    before = relay.connects
    server = relay_env["servers"]["relay"]
    server.should_exit = True  # the relay goes away
    end = time.time() + 10
    while True:  # until the port refuses connections
        try:
            socket.create_connection(("127.0.0.1", relay_env["relay_port"]), timeout=0.2).close()
        except OSError:
            break
        assert time.time() < end, "fake relay did not stop"
        time.sleep(0.05)
    time.sleep(1.0)  # several failed polls with backoff
    relay_env["servers"]["relay"] = serve(fake.asgi(), relay_env["relay_port"])  # back again
    fake.push({"message_id": "m-after-drop", "run_id": "r", "kind": "call", "tool": "describe",
               "args": {}, "deadline": iso_in(10)})
    [reply] = fake.wait_reply("m-after-drop")
    assert reply["output"]["contract_version"] == "1"
    assert relay.connects > before
