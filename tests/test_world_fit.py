"""World 2.0.0 fit (docs/simhours-factory-guide.md): shapes, argument names, https guard."""
import asyncio
import json
import logging

import pytest

from apps.halden.policy import V1
from apps.halden.reader import KeywordReader
from apps.halden.service import Desk
from apps.halden.state import State
from apps.halden.world import (ArgAdapter, FakeWorld, HttpWorld, WorldNotAllowed, WorldRefused,
                               fake_tools_list, from_world_args, to_order, to_ticket, world_url_ok)
from factory.orders import Factory
from factory.records import Records
from frontdoor.router import Router
from frontdoor.store import Store


# ---- adapters ------------------------------------------------------------------------------
def test_ticket_reads_the_top_level_text():
    raw = {"ticket_id": "T-1", "text": "The tent is unused, refund please.", "replies": [],
           "merged_into": None,
           "ticket": {"ticket_id": "T-1", "text": "", "customer": "c@example.com",
                      "subject": "Return", "order_id": "HT-9"}}
    t = to_ticket(raw)
    assert t.messages == ["The tent is unused, refund please."]
    assert t.customer_email == "c@example.com" and t.order_ref == "HT-9" and t.ticket_id == "T-1"


def test_ticket_with_customer_id():
    t = to_ticket({"ticket_id": "T-2", "text": "hi", "ticket": {"customer_id": "cus_42"}})
    assert t.customer_id == "cus_42" and t.customer_email == ""


def test_order_world_2_fields_are_cents():
    raw = {"order_id": "HT-5", "customer": {"id": "cus_1", "email": "A@Example.com"},
           "delivered_on": "2026-12-01", "gift": True, "dispute_open": True, "shipping_fee": 695,
           "lines": [{"line_id": "L1", "name": "Stove kit", "paid": 18000, "list_price": 20000,
                      "final_sale": False, "refunded": 0, "remaining": 18000,
                      "kit_parts": [{"name": "Stove", "list_price": 15000},
                                    {"name": "Pot", "list_price": 5000}]},
                     {"line_id": "L2", "name": "Fuel", "paid": 900, "remaining": 400,
                      "final_sale": True}]}
    o = to_order(raw)
    assert (o.customer_id, o.customer_email) == ("cus_1", "a@example.com")
    assert o.gift and o.open_dispute and o.shipping_fee_cents == 695
    l1, l2 = o.lines
    assert l1.price_cents == 18000 and [p.list_price_cents for p in l1.kit_parts] == [15000, 5000]
    assert l2.final_sale and l2.refunded_cents == 500  # from remaining
    assert to_order({"order_id": "x", "delivered_on": "2026-12-01",
                     "lines": [{"paid": "180.00"}]}).lines[0].price_cents == 18000  # dollars text


# ---- argument names: the one place ---------------------------------------------------------
def schema(props: dict, required=()):
    return {"type": "object", "required": list(required),
            "properties": {k: {"type": v} for k, v in props.items()}}


def test_adapter_uses_the_names_the_world_declares():
    tools = [{"name": "payments_refund", "inputSchema": schema(
        {"order_id": "string", "line": "string", "amount_cents": "integer",
         "include_shipping": "boolean", "idempotency_key": "string"},
        ["order_id", "line", "amount_cents", "idempotency_key"])}]
    a = ArgAdapter(tools)
    args = a.build("payments_refund", {"order_id": "HT-1", "line_id": "L1", "amount": 4500,
                                       "shipping": 695, "reason": "R3"}, "k1")
    assert args == {"order_id": "HT-1", "line": "L1", "amount_cents": 4500,
                    "include_shipping": True, "idempotency_key": "k1"}  # reason has no field


def test_adapter_logs_mismatches_clearly(caplog):
    tools = [{"name": "teamchat_post", "inputSchema": schema(
        {"channel": "string", "msg": "string", "priority": "string"}, ["channel", "priority"])}]
    with caplog.at_level(logging.WARNING, logger="halden.world"):
        args = ArgAdapter(tools).build("teamchat_post", {"channel": "refunds", "text": "x"}, "k")
    assert args == {"channel": "refunds"}
    text = caplog.text
    assert "WORLD SCHEMA MISMATCH teamchat_post: no field for text" in text
    assert "no idempotency_key field" in text and "world requires priority" in text


def test_adapter_without_schema_uses_the_first_names():
    args = ArgAdapter(None).build("helpdesk_customer_returns", {"customer": "c@x", "days": 90})
    assert args == {"customer": "c@x", "days": 90}


def test_fake_schemas_round_trip_through_the_adapter():
    a = ArgAdapter(fake_tools_list())
    assert a.check() == []
    args = a.build("teamchat_request_approval", {"channel": "refund-approvals", "subject": "s",
                                                 "amount": 41200, "ticket_id": "T"}, "k")
    assert from_world_args("teamchat_request_approval", args) == {
        "channel": "refund-approvals", "summary": "s", "amount_cents": 41200,
        "ticket_id": "T", "idempotency_key": "k"}


# ---- https guard ---------------------------------------------------------------------------
def test_world_url_guard(monkeypatch):
    monkeypatch.delenv("HARNESS_ALLOW_HTTP_WORLD", raising=False)
    assert world_url_ok("https://simhours.example/api/mcp/runs/r1")
    assert not world_url_ok("http://127.0.0.1:9/mcp")
    assert not world_url_ok("synthetic://contract-check")
    assert not world_url_ok("")
    monkeypatch.setenv("HARNESS_ALLOW_HTTP_WORLD", "1")
    assert world_url_ok("http://127.0.0.1:9/mcp")
    assert not world_url_ok("http://example.com/mcp")  # never a remote http world


def test_http_world_never_calls_a_non_https_world(monkeypatch):
    monkeypatch.delenv("HARNESS_ALLOW_HTTP_WORLD", raising=False)
    w = HttpWorld("mcp://contract-check/fake", "tok")
    w._mcp._post = lambda *_a, **_k: pytest.fail("network call to a non-https world")
    with pytest.raises(WorldNotAllowed):
        w.helpdesk_get_ticket("T-1")


# ---- the desk on world 2.0.0 shapes ----------------------------------------------------------
@pytest.fixture
def desk(tmp_path):
    w = FakeWorld()
    return Desk(w, State(str(tmp_path / "s.db")), V1, KeywordReader(), "1.0.0"), w


def jacket(order_id, email):
    return {"order_id": order_id, "customer_email": email, "delivered_on": "2026-12-01",
            "gift": False, "dispute_open": False, "shipping_fee": 0,
            "lines": [{"line_id": f"{order_id}-1", "name": "Rain jacket", "paid": 18000,
                       "final_sale": False, "refunded": 0}]}


def test_ticket_created_uses_the_payload_order_id(desk):
    d, w = desk
    w.add_order(jacket("HT-77", "someone@example.com"))
    w.add_ticket("T-77", "different@example.com", "Rain jacket too big, tags on. Refund please.")
    out = d.handle({"kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z",
                    "payload": {"ticket_id": "T-77", "order_id": "HT-77"}})
    assert out["status"] == "handled" and w.money() == [("refund", 17200)]


def test_customer_returns_asked_by_customer(desk):
    d, w = desk
    w.add_order(jacket("HT-78", "many@example.com"))
    w.returns["many@example.com"] = 4  # R11: more than 3 recent returns
    w.add_ticket("T-78", "many@example.com", "Rain jacket unused, refund please.")
    d.handle({"kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z",
              "payload": {"ticket_id": "T-78", "order_id": "HT-78"}})
    assert w.statuses["T-78"] == "with_person" and w.money() == []


def test_hash_channel_is_unknown_to_the_world():
    with pytest.raises(WorldRefused, match="channel_unknown"):
        FakeWorld().teamchat_post("#refund-approvals", "x", "k")
    assert V1.approval_channel == "refund-approvals"


def test_refund_is_per_line_and_refuses_above_remaining():
    w = FakeWorld()
    w.add_order({**jacket("HT-79", "a@b"), "shipping_fee": 695})
    w.payments_refund("HT-79", "HT-79-1", 18000, "k1", shipping_cents=695)
    with pytest.raises(WorldRefused, match="remaining"):
        w.payments_refund("HT-79", "HT-79-1", 1, "k2")
    assert w.orders["HT-79"]["lines"][0]["remaining"] == 0


# ---- factory: tools/list snapshot at the start of a run ----------------------------------
class ToolsClient:
    calls = 0

    def __init__(self, *_a):
        pass

    def list_tools(self):
        ToolsClient.calls += 1
        tools = [t for t in fake_tools_list() if t["name"] != "payments_label"]
        bad = schema({"order_id": "string", "line_id": "string", "amount": "integer",
                      "idempotency_key": "string", "currency": "string"}, ["currency"])
        return [t if t["name"] != "payments_refund" else {**t, "inputSchema": bad} for t in tools]


def test_factory_saves_world_tools_and_mismatches(tmp_path):
    f = Factory(Store(str(tmp_path / "fd.db")), Router(), workdir=tmp_path,
                records=Records(tmp_path / "records"), world_client=ToolsClient)
    order = {"order_id": "o1", "run_id": "run-1", "kind": "new_product",
             "world": {"mcp_url": "https://simhours.example/api/mcp/runs/run-1",
                       "factory_token": "ft"}}
    issues = asyncio.run(f.snapshot_world_tools(order, "p"))
    saved = json.loads((tmp_path / "run-1" / "world-tools.json").read_text())
    assert len(saved["tools"]) == len(fake_tools_list()) - 1
    assert saved["mismatches"] == issues
    assert any("payments_refund: world requires currency" in i for i in issues)
    assert "ft" not in json.dumps(saved)  # no token written


def test_factory_does_not_call_a_synthetic_world(tmp_path):
    ToolsClient.calls = 0
    f = Factory(Store(str(tmp_path / "fd.db")), Router(), workdir=tmp_path,
                records=Records(tmp_path / "records"), world_client=ToolsClient)
    order = {"order_id": "o2", "run_id": "run-2", "kind": "new_product",
             "world": {"mcp_url": "mcp://synthetic/contract-check", "factory_token": "ft"}}
    assert asyncio.run(f.snapshot_world_tools(order, "p")) is None
    assert ToolsClient.calls == 0 and not (tmp_path / "run-2").exists()
