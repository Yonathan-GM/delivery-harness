"""Factory contract v1 (docs/simhours-factory-guide.md, "Tools your harness exposes";
it overrides docs/brief.md where they differ): every tool's output,
on normal and error paths, over HTTP and over the relay, against a strict schema.

Strict means: the right JSON types, enums where the brief lists values, no null
anywhere, no keys the table does not name, and the same order_id or request_id
in a new message gets the exact same answer. The schemas are written here from
the brief, not imported from the front door.
"""
import asyncio
import json
import re
import threading
import time
import urllib.request
from datetime import datetime, timezone

import pytest

from frontdoor import auth
from frontdoor.app import create_app
from frontdoor.relay import Relay, RelayClient
from frontdoor.router import Router
from frontdoor.store import Store
from tests.test_frontdoor import fake_app_version, free_port, serve
from tests.test_relay import RELAY_KEY, FakeRelay

S = {"type": "string"}


def obj(props, required=None):
    return {"type": "object", "properties": props,
            "required": list(props) if required is None else required}


# Required fields first in each row of the guide's table; the ones in brackets are optional.
CONTRACT = {
    "describe": obj({"contract_version": {"type": "string", "enum": ["1"]}, "name": S,
                     "version": S, "repo_url": S, "harnesses": {"type": "array", "items": S},
                     "models": {"type": "array", "items": S}},
                    required=["contract_version", "name", "version"]),
    "submit_order": obj({"accepted": {"type": "boolean"}, "product_id": S, "message": S},
                        required=["accepted"]),
    "order_status": obj({"state": {"type": "string", "enum": [
        "queued", "discovering", "building", "testing", "deploying", "live", "failed"]},
        "stage": S, "note": S,
        "release": {"type": "string", "pattern": r"^\d+\.\d+\.\d+"}},  # a version, not an object
        required=["state"]),
    "deliver": obj({"request_id": S, "status": {"type": "string",
                                                "enum": ["handled", "deferred", "rejected"]},
                    "served_by_version": S, "summary": {"type": "string", "maxLength": 2000}},
                   required=["request_id", "status"]),
}
HTTP_TOOL_ERROR = obj({"error": S})  # isError: true results over HTTP
RELAY_ERROR = obj({"code": {"type": "string", "pattern": r"^[a-z][a-z0-9_.]{0,63}$"},
                   "message": S}, required=["code"])  # endpoint_reply's error


def violations(value, schema, path="$") -> list[str]:
    """Strict check: types, enums, patterns, required keys, no extra keys, no nulls."""
    if value is None:
        return [f"{path}: null"]
    kind = schema["type"]
    if kind == "object":
        if not isinstance(value, dict):
            return [f"{path}: not an object"]
        props = schema["properties"]
        out = [f"{path}.{k}: missing" for k in schema["required"] if k not in value]
        out += [f"{path}.{k}: not in the contract" for k in value if k not in props]
        for k, v in value.items():
            if k in props:
                out += violations(v, props[k], f"{path}.{k}")
        return out
    if kind == "array":
        if not isinstance(value, list):
            return [f"{path}: not a list"]
        return [e for i, v in enumerate(value) for e in violations(v, schema["items"], f"{path}[{i}]")]
    if kind == "boolean":
        return [] if isinstance(value, bool) else [f"{path}: not a boolean"]
    if not isinstance(value, str):
        return [f"{path}: not a string"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{path}: {value!r} not in {schema['enum']}"]
    if "pattern" in schema and not re.match(schema["pattern"], value):
        return [f"{path}: {value!r} does not match {schema['pattern']}"]
    if "maxLength" in schema and len(value) > schema["maxLength"]:
        return [f"{path}: {len(value)} chars, more than {schema['maxLength']}"]
    return []


def weird_app():
    """A product version that answers outside the contract: unknown status, null summary."""
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def deliver(request):
        body = await request.json()
        if body["request_id"].startswith("long"):  # a summary over the 2,000-char limit
            return JSONResponse({"status": "handled", "summary": "x" * 3000})
        return JSONResponse({"status": "ok", "summary": None, "extra": 1})

    return Starlette(routes=[Route("/deliver", deliver, methods=["POST"])])


# ---- the two transports ---------------------------------------------------------------
SECRET = "contract-secret"
_ids = iter(range(1, 1_000_000))


class Http:
    name = "http"

    def __init__(self, url):
        self.url = url

    def raw_call(self, tool, args):
        """(structuredContent, isError, text) for one new signed message."""
        body = json.dumps({"jsonrpc": "2.0", "id": next(_ids), "method": "tools/call",
                           "params": {"name": tool, "arguments": args}}).encode()
        msg_id, ts = f"msg_contract_{next(_ids)}", int(time.time())
        req = urllib.request.Request(self.url, data=body, headers={
            "Content-Type": "application/json", "webhook-id": msg_id,
            "webhook-timestamp": str(ts),
            "webhook-signature": auth.sign_webhook(SECRET, msg_id, ts, body)})
        with urllib.request.urlopen(req, timeout=30) as r:
            result = json.loads(r.read())["result"]
        return result["structuredContent"], result["isError"], result["content"][0]["text"]

    def call(self, tool, args):
        data, is_error, text = self.raw_call(tool, args)
        assert json.loads(text) == data  # the text copy says the same thing
        return data, is_error


class OverRelay:
    name = "relay"

    def __init__(self, fake):
        self.fake = fake

    def call(self, tool, args):
        mid = f"m-contract-{next(_ids)}"
        deadline = datetime.fromtimestamp(time.time() + 15, timezone.utc).isoformat()
        self.fake.push({"message_id": mid, "run_id": "r", "kind": "call", "tool": tool,
                        "args": args, "deadline": deadline})
        [reply] = self.fake.wait_reply(mid)
        assert ("output" in reply) != ("error" in reply), reply
        return (reply["error"], True) if "error" in reply else (reply["output"], False)


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    calls: list = []
    live_port, weird_port, fd_port, relay_port = free_port(), free_port(), free_port(), free_port()
    serve(fake_app_version("v1", calls), live_port)
    serve(weird_app(), weird_port)
    router = Router()
    router.add_version("p", "v1", f"http://127.0.0.1:{live_port}")
    router.switch("p", "v1")
    router.add_version("weird", "w1", f"http://127.0.0.1:{weird_port}")
    router.switch("weird", "w1")
    store = Store(str(tmp_path_factory.mktemp("contract") / "fd.sqlite3"))

    async def on_order(_order, _product_id):
        pass

    app = create_app(on_order=on_order, store=store, router=router, secret=SECRET)
    serve(app, fd_port)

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

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    yield {"store": store, "transports": [Http(f"http://127.0.0.1:{fd_port}/mcp"),
                                          OverRelay(fake)], "http_url": f"http://127.0.0.1:{fd_port}/mcp"}
    loop.call_soon_threadsafe(box["task"].cancel)
    thread.join(timeout=5)


TRANSPORTS = ["http", "relay"]


def transport(world, name):
    return next(t for t in world["transports"] if t.name == name)


def assert_ok(tool, data, is_error):
    assert not is_error, data
    assert violations(data, CONTRACT[tool]) == [], (tool, data)


def assert_tool_error(t, data, is_error):
    assert is_error, data
    schema = HTTP_TOOL_ERROR if t.name == "http" else RELAY_ERROR
    assert violations(data, schema) == [], data


# ---- tools/list -------------------------------------------------------------------------
def test_every_tool_declares_an_output_schema_that_accepts_contract_outputs(world):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
    ts = int(time.time())
    req = urllib.request.Request(world["http_url"], data=body, headers={
        "Content-Type": "application/json", "webhook-id": "msg_list", "webhook-timestamp": str(ts),
        "webhook-signature": auth.sign_webhook(SECRET, "msg_list", ts, body)})
    with urllib.request.urlopen(req, timeout=10) as r:
        tools = {t["name"]: t for t in json.loads(r.read())["result"]["tools"]}
    assert set(tools) == set(CONTRACT)
    for name, spec in tools.items():
        declared = spec["outputSchema"]
        assert declared["type"] == "object" and declared.get("additionalProperties") is False
        assert set(declared["properties"]) == set(CONTRACT[name]["properties"]), name
        assert set(declared["required"]) == set(CONTRACT[name]["required"]), name


# ---- normal paths -----------------------------------------------------------------------
@pytest.mark.parametrize("via", TRANSPORTS)
def test_describe(world, via):
    data, err = transport(world, via).call("describe", {})
    assert_ok("describe", data, err)
    assert data["contract_version"] == "1"


@pytest.mark.parametrize("via", TRANSPORTS)
def test_submit_order_and_repeat_give_the_exact_same_answer(world, via):
    t = transport(world, via)
    order = {"order_id": f"contract-o-{via}", "run_id": "r", "kind": "new_product",
             "client_name": "Halden Trail", "request_text": "refund desk"}
    first, err = t.call("submit_order", order)
    assert_ok("submit_order", first, err)
    assert first["accepted"] is True and first["message"] == "order accepted"
    again, _ = t.call("submit_order", order)  # same order_id, new message
    assert json.dumps(again) == json.dumps(first)


def test_submit_order_repeat_is_byte_identical_over_http_and_across_transports(world):
    http, relay = transport(world, "http"), transport(world, "relay")
    order = {"order_id": "contract-o-bytes", "kind": "new_product", "client_name": "Halden Trail"}
    _, _, text1 = http.raw_call("submit_order", order)
    _, _, text2 = http.raw_call("submit_order", order)
    assert text1 == text2
    via_relay, _ = relay.call("submit_order", order)
    assert via_relay == json.loads(text1)


@pytest.mark.parametrize("via", TRANSPORTS)
def test_order_status_without_release_omits_it(world, via):
    t = transport(world, via)
    t.call("submit_order", {"order_id": f"contract-s-{via}", "kind": "new_product"})
    data, err = t.call("order_status", {"order_id": f"contract-s-{via}"})
    assert_ok("order_status", data, err)
    assert data["state"] == "queued" and "release" not in data


@pytest.mark.parametrize("via", TRANSPORTS)
def test_order_status_release_is_the_version_string(world, via):
    t, store = transport(world, via), world["store"]
    oid = f"contract-live-{via}"
    t.call("submit_order", {"order_id": oid, "kind": "new_product"})
    store.update_order(oid, None, state="live", stage="live", note=None,
                       release={"product_id": "p", "version": "1.0.0", "repo_url": None,
                                "commit_sha": None, "notes": "gate passed"})
    data, err = t.call("order_status", {"order_id": oid})
    assert_ok("order_status", data, err)
    assert data["release"] == "1.0.0"


@pytest.mark.parametrize("via", TRANSPORTS)
def test_deliver_handled_and_repeat(world, via):
    t = transport(world, via)
    args = {"product_id": "p", "request_id": f"contract-d-{via}", "kind": "ticket.created",
            "virtual_now": "2026-12-14T09:00:00Z", "payload": {}}
    first, err = t.call("deliver", args)
    assert_ok("deliver", first, err)
    assert first["status"] == "handled" and first["served_by_version"] == "v1"
    assert first["request_id"] == args["request_id"]
    again, _ = t.call("deliver", args)
    assert json.dumps(again) == json.dumps(first)


@pytest.mark.parametrize("via", TRANSPORTS)
def test_deliver_to_a_product_not_live(world, via):
    data, err = transport(world, via).call("deliver", {"product_id": "nobody",
                                                       "request_id": f"contract-nl-{via}"})
    assert_ok("deliver", data, err)
    assert data["status"] == "rejected" and data["served_by_version"] == ""


@pytest.mark.parametrize("via", TRANSPORTS)
def test_deliver_app_answer_outside_the_contract_is_cleaned(world, via):
    data, err = transport(world, via).call("deliver", {"product_id": "weird",
                                                       "request_id": f"contract-w-{via}"})
    assert_ok("deliver", data, err)
    assert data["status"] == "rejected" and data["summary"] == ""


# ---- error paths ------------------------------------------------------------------------
BAD_INPUT = [
    ("order_status", {"order_id": "no-such-order"}),
    ("order_status", {}),
    ("submit_order", {"order_id": "bad-kind", "kind": "nonsense"}),
    ("submit_order", {"kind": "new_product"}),
    ("submit_order", {"order_id": "change-without-product", "kind": "change"}),
    ("deliver", {"product_id": "p"}),
    ("deliver", {"request_id": "no-product"}),
]


@pytest.mark.parametrize("via", TRANSPORTS)
@pytest.mark.parametrize("tool,args", BAD_INPUT)
def test_bad_input_is_a_clean_tool_error(world, via, tool, args):
    t = transport(world, via)
    data, err = t.call(tool, args)
    assert_tool_error(t, data, err)


def test_arguments_that_are_not_an_object_over_http(world):
    t = transport(world, "http")
    data, err = t.call("deliver", ["not", "an", "object"])
    assert_tool_error(t, data, err)
    assert data["error"] == "arguments must be an object"


@pytest.mark.parametrize("via", TRANSPORTS)
def test_deliver_summary_is_cut_to_2000_chars(world, via):
    data, err = transport(world, via).call("deliver", {"product_id": "weird",
                                                       "request_id": f"long-{via}"})
    assert_ok("deliver", data, err)
    assert data["status"] == "handled" and len(data["summary"]) == 2000
