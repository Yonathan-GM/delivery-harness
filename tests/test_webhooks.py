"""Standard Webhooks signing and webhook-id dedupe at the front door, over real HTTP."""
import base64
import json
import os
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import pytest

RAW_SECRET = "test-secret"
os.environ["SIMHOURS_SECRET"] = RAW_SECRET
os.environ["SIMHOURS_SIGNING_SECRET"] = RAW_SECRET

from frontdoor import auth  # noqa: E402
from frontdoor.app import create_app  # noqa: E402
from frontdoor.router import Router  # noqa: E402
from frontdoor.store import Store  # noqa: E402
from tests.test_frontdoor import fake_app_version, free_port, serve  # noqa: E402

WHSEC = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()


def make_frontdoor(tmp_path, secret, name):
    calls: list = []
    app_port, fd_port = free_port(), free_port()
    serve(fake_app_version("v1", calls), app_port)
    router = Router()
    router.add_version("p", "v1", f"http://127.0.0.1:{app_port}")
    router.switch("p", "v1")
    runs = {"submit_order": 0, "deliver": 0}
    app = create_app(store=Store(str(tmp_path / f"{name}.sqlite3")), router=router, secret=secret)
    tools = app.state.tools
    for tool in runs:  # count every time a tool really runs
        original = getattr(tools, tool)

        async def counted(args, _tool=tool, _original=original):
            runs[_tool] += 1
            return await _original(args)

        setattr(tools, tool, counted)
    serve(app, fd_port)
    return {"url": f"http://127.0.0.1:{fd_port}/mcp", "calls": calls, "runs": runs}


@pytest.fixture(scope="module")
def raw_fd(tmp_path_factory):
    return make_frontdoor(tmp_path_factory.mktemp("raw"), RAW_SECRET, "raw")


@pytest.fixture(scope="module")
def whsec_fd(tmp_path_factory):
    return make_frontdoor(tmp_path_factory.mktemp("whsec"), WHSEC, "whsec")


_ids = iter(range(1, 1_000_000))


def body_for(method, params=None):
    return json.dumps({"jsonrpc": "2.0", "id": next(_ids), "method": method,
                       "params": params or {}}).encode()


def post(url, body, *, secret, msg_id=None, ts=None, sent_body=None, bearer=None,
         signature=None):
    msg_id = msg_id or f"msg_{next(_ids)}"
    ts = int(time.time()) if ts is None else ts
    headers = {"Content-Type": "application/json",
               "webhook-id": msg_id, "webhook-timestamp": str(ts),
               "webhook-signature": signature or auth.sign_webhook(secret, msg_id, ts, body)}
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    req = urllib.request.Request(url, data=sent_body or body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


# ---- signing -----------------------------------------------------------------
def test_published_standard_webhooks_vector():
    sig = auth.sign_webhook("whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw",
                            "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, b'{"test": 2432232314}')
    assert sig == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


def test_valid_signature_passes_with_raw_secret(raw_fd):
    status, raw = post(raw_fd["url"], body_for("ping"), secret=RAW_SECRET)
    assert status == 200 and json.loads(raw)["result"] == {}


def test_valid_signature_passes_with_whsec_secret(whsec_fd):
    status, _ = post(whsec_fd["url"], body_for("ping"), secret=WHSEC)
    assert status == 200


def test_whsec_key_is_the_decoded_bytes_not_the_string():
    msg = auth.sign_webhook(WHSEC, "m", 1, b"{}")
    assert msg == auth.sign_webhook("0123456789abcdef0123456789abcdef", "m", 1, b"{}")
    assert msg != auth.sign_webhook("raw:" + WHSEC, "m", 1, b"{}")


def test_any_matching_signature_in_the_list_passes(raw_fd):
    body, msg_id, ts = body_for("ping"), "msg_multi", int(time.time())
    good = auth.sign_webhook(RAW_SECRET, msg_id, ts, body)
    other = auth.sign_webhook("old-secret", msg_id, ts, body)
    status, _ = post(raw_fd["url"], body, secret=RAW_SECRET, msg_id=msg_id, ts=ts,
                     signature=f"{other} v1a,ignored {good}")
    assert status == 200


def test_tampered_body_refused(raw_fd):
    tampered = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
    assert post(raw_fd["url"], body_for("ping"), secret=RAW_SECRET, sent_body=tampered)[0] == 401


def test_wrong_secret_refused(raw_fd, whsec_fd):
    assert post(raw_fd["url"], body_for("ping"), secret="wrong")[0] == 401
    assert post(whsec_fd["url"], body_for("ping"), secret=RAW_SECRET)[0] == 401


def test_hour_old_timestamp_refused(raw_fd):
    old = int(time.time()) - 3600
    assert post(raw_fd["url"], body_for("ping"), secret=RAW_SECRET, ts=old)[0] == 401


def test_bearer_optional_but_checked_when_present(raw_fd):
    assert post(raw_fd["url"], body_for("ping"), secret=RAW_SECRET, bearer=RAW_SECRET)[0] == 200
    assert post(raw_fd["url"], body_for("ping"), secret=RAW_SECRET, bearer="nope")[0] == 401


# ---- webhook-id dedupe ---------------------------------------------------------
def test_repeated_webhook_id_returns_first_response_submit_order_runs_once(raw_fd):
    order = {"order_id": "wh-o-1", "run_id": "r", "kind": "new_product",
             "client_name": "Halden Trail", "request_text": "refund desk"}
    body = body_for("tools/call", {"name": "submit_order", "arguments": order})
    ts = int(time.time())
    first = post(raw_fd["url"], body, secret=RAW_SECRET, msg_id="msg_order", ts=ts)
    second = post(raw_fd["url"], body, secret=RAW_SECRET, msg_id="msg_order", ts=ts)
    assert first[0] == 200 and first == second
    assert raw_fd["runs"]["submit_order"] == 1


def test_repeated_webhook_id_returns_first_response_deliver_runs_once(raw_fd):
    args = {"product_id": "p", "request_id": "wh-r-1", "kind": "ticket.created", "payload": {}}
    body = body_for("tools/call", {"name": "deliver", "arguments": args})
    ts = int(time.time())
    first = post(raw_fd["url"], body, secret=RAW_SECRET, msg_id="msg_deliver", ts=ts)
    second = post(raw_fd["url"], body, secret=RAW_SECRET, msg_id="msg_deliver", ts=ts)
    assert first[0] == 200 and first == second
    assert json.loads(first[1])["result"]["structuredContent"]["status"] == "handled"
    assert raw_fd["runs"]["deliver"] == 1
    assert [c for c in raw_fd["calls"] if c[1] == "wh-r-1"] == [("v1", "wh-r-1")]


def test_concurrent_repeats_of_one_webhook_id_wait_for_the_first(whsec_fd):
    args = {"product_id": "p", "request_id": "wh-burst", "kind": "ticket.created"}
    body = body_for("tools/call", {"name": "deliver", "arguments": args})
    ts = int(time.time())
    with ThreadPoolExecutor(5) as pool:
        results = list(pool.map(lambda _: post(whsec_fd["url"], body, secret=WHSEC,
                                               msg_id="msg_burst", ts=ts), range(5)))
    assert results[0][0] == 200 and all(r == results[0] for r in results)
    assert whsec_fd["runs"]["deliver"] == 1
    assert len([c for c in whsec_fd["calls"] if c[1] == "wh-burst"]) == 1


def test_refused_call_does_not_claim_the_webhook_id(raw_fd):
    body, ts = body_for("ping"), int(time.time())
    assert post(raw_fd["url"], body, secret="wrong", msg_id="msg_claim", ts=ts)[0] == 401
    assert post(raw_fd["url"], body, secret=RAW_SECRET, msg_id="msg_claim", ts=ts)[0] == 200
