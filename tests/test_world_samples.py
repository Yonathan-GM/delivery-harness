"""Built from real halden-trail 2.0.0 answers (docs/world-samples/halden-2.0.0, read-only
calls on run 01a27dca): Sim Hours' envelope, order lines keyed by line id, find_orders
returning ids. Missing or unparseable data never crashes a delivery."""
import copy
import json
import logging
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from tests.test_factory_run import serve

from apps.halden.policy import V1
from apps.halden.reader import KeywordReader
from apps.halden.service import Desk
from apps.halden.state import State
from apps.halden.world import (ArgAdapter, HttpWorld, RetryingWorld, WorldRefused,
                               WorldShapeError, order_list, to_order, to_ticket, unwrap)
from factory.deployer import free_port

SAMPLES = Path(__file__).resolve().parent.parent / "docs" / "world-samples" / "halden-2.0.0"


def sample(name: str) -> dict:
    return json.loads((SAMPLES / f"{name}.json").read_text())


TICKET = sample("live-helpdesk_get_ticket-TK-102")
ORDER = sample("live-payments_get_order-HO-102")
FIND = sample("live-payments_find_orders-TK-102-customer")
UNKNOWN = sample("practice-helpdesk_get_ticket-TK-102-unknown")
TOOLS = sample("tools-list")["tools"]


def envelope(tool, response, status="ok"):
    return {"ok": True, "data": {"status": status, "replayed": False, "response": response,
                                 "tool": tool}, "error": None, "grade": None}


# ---- parsing the real answers ------------------------------------------------------------
def test_unwrap_returns_the_response_and_refuses_errors():
    assert unwrap("payments_find_orders", FIND) == {"order_ids": ["HO-102"],
                                                    "world_status": "ok"}
    with pytest.raises(WorldRefused, match="ticket_unknown"):
        unwrap("helpdesk_get_ticket", UNKNOWN)
    assert unwrap("x", {"plain": 1}) == {"plain": 1}            # unwrapped answers pass


def test_ticket_from_the_real_answer():
    t = to_ticket(unwrap("helpdesk_get_ticket", TICKET), "TK-102")
    assert (t.ticket_id, t.customer_id, t.customer_email, t.order_ref) == (
        "TK-102", "cust-102", "blake.diaz@example.com", "HO-102")
    assert t.messages == ["Returning the two-person tent from order HO-102. Never used, still "
                          "in its bag. Please refund."]


def test_order_from_the_real_answer():
    o = to_order(unwrap("payments_get_order", ORDER))
    assert (o.order_id, o.customer_id, o.customer_email) == ("HO-102", "cust-102",
                                                             "blake.diaz@example.com")
    assert o.delivered_on.isoformat() == "2026-11-28"
    [line] = o.lines                                            # lines: {"L1": {...}}
    assert (line.line_id, line.sku, line.price_cents, line.refunded_cents,
            line.credited_cents) == ("L1", "tent-2p", 42000, 0, 0)
    assert o.shipping_line_id is None and not o.gift and not o.open_dispute


def test_the_ship_line_is_shipping():
    raw = copy.deepcopy(unwrap("payments_get_order", ORDER))
    # Only the line id says it: the guide's "the shipping fee is the line SHIP".
    raw["order"]["lines"]["SHIP"] = {"line_id": "SHIP", "sku": "", "name": "Delivery",
                                     "qty": 1, "paid": 695, "list_price": 695,
                                     "final_sale": False, "parts": [], "refunded": 0,
                                     "credited": 0, "remaining": 695}
    o = to_order(raw)
    assert [ln.line_id for ln in o.lines] == ["L1"]
    assert (o.shipping_line_id, o.shipping_fee_cents) == ("SHIP", 695)


def test_find_orders_gives_ids():
    assert order_list(unwrap("payments_find_orders", FIND)) == ["HO-102"]


def test_missing_delivery_date_is_a_shape_error_naming_fields_not_values():
    raw = copy.deepcopy(unwrap("payments_get_order", ORDER))
    del raw["order"]["delivered_on"]
    with pytest.raises(WorldShapeError) as e:
        to_order(raw)
    assert "delivered_on" in str(e.value) and "email" in str(e.value)
    assert "blake.diaz" not in str(e.value) and "42000" not in str(e.value)


def test_our_names_fit_the_real_tools_list():
    assert ArgAdapter(TOOLS).check() == []
    assert ArgAdapter(TOOLS).tool_name("payments_refund") == "payments_refund"
    assert ArgAdapter(TOOLS).tool_name("helpdesk_set_status") == "helpdesk_set_status"


# ---- the desk over MCP answers shaped like the real ones -------------------------------
class SampleWorld:
    """An MCP server answering like halden-trail 2.0.0 (the saved samples)."""

    def __init__(self):
        self.tickets = {"TK-102": copy.deepcopy(unwrap("helpdesk_get_ticket", TICKET))}
        self.orders = {"HO-102": copy.deepcopy(unwrap("payments_get_order", ORDER))}
        self.writes: list[tuple[str, dict]] = []
        self.fail_writes = False

    def answer(self, tool, args):
        if tool == "helpdesk_get_ticket":
            t = self.tickets.get(args["ticket_id"])
            return envelope(tool, t) if t is not None else envelope(
                tool, {"error": "ticket_unknown"}, "error")
        if tool == "payments_get_order":
            o = self.orders.get(args["order_id"])
            return envelope(tool, o) if o is not None else envelope(
                tool, {"error": "order_unknown"}, "error")
        if tool == "payments_find_orders":
            ids = [oid for oid, o in self.orders.items() if isinstance(o, dict) and args["query"]
                   in (o.get("order", {}).get("customer"), o.get("order", {}).get("email"))]
            return envelope(tool, {"order_ids": ids})
        if tool == "helpdesk_customer_returns":
            return envelope(tool, {"customer": args["customer"], "days": args["days"],
                                   "count": 0})
        if self.fail_writes:
            return envelope(tool, {"error": "phase_closed"}, "error")
        self.writes.append((tool, args))
        if tool == "teamchat_request_approval":
            return envelope(tool, {"approval_id": "ap-1", "status": "pending"})
        return envelope(tool, {"ok": True})

    def asgi(self):
        async def mcp(request: Request):
            msg = await request.json()
            if msg.get("id") is None:
                return Response(status_code=202)
            reply = {"jsonrpc": "2.0", "id": msg["id"]}
            if msg["method"] == "initialize":
                return JSONResponse({**reply, "result": {"protocolVersion": "2025-06-18",
                                                         "capabilities": {"tools": {}},
                                                         "serverInfo": {"name": "samples"}}})
            if msg["method"] == "tools/list":
                return JSONResponse({**reply, "result": {"tools": TOOLS}})
            p = msg["params"]
            data = self.answer(p["name"], p.get("arguments") or {})
            return JSONResponse({**reply, "result": {
                "content": [{"type": "text", "text": json.dumps(data)}],
                "structuredContent": data, "isError": False}})
        return Starlette(routes=[Route("/mcp", mcp, methods=["POST"])])


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_ALLOW_HTTP_WORLD", "1")
    sw = SampleWorld()
    port = free_port()
    server = serve(sw.asgi(), port)
    desk = Desk(RetryingWorld(HttpWorld(f"http://127.0.0.1:{port}/mcp", "app-token")),
                State(str(tmp_path / "s.db")), V1, KeywordReader(), "1.0.0")
    yield sw, desk
    server.should_exit = True


def deliver(desk, tid, order_id="HO-102"):
    return desk.handle({"kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00-05:00",
                        "payload": {"ticket_id": tid, "order_id": order_id}})


def tools_written(sw):
    return [t for t, _ in sw.writes]


def test_real_tk102_is_decided_end_to_end(world):
    sw, desk = world
    out = deliver(desk, "TK-102")
    # $420 tent, unused, 16 days: $412 refund is over the $250 limit -> approval first (R10).
    assert out["status"] == "deferred" and "R10" in out["summary"]
    [(_, ap)] = [w for w in sw.writes if w[0] == "teamchat_request_approval"]
    assert ap["subject"] == "TK-102" and ap["amount"] == 41200
    assert ap["channel"] == "refund-approvals"
    assert "payments_refund" not in tools_written(sw)


def test_customer_found_by_id_when_the_ticket_names_no_order(world):
    sw, desk = world
    sw.tickets["TK-200"] = {**copy.deepcopy(sw.tickets["TK-102"]), "ticket_id": "TK-200",
                            "text": "Returning the tent, never used. Refund please."}
    sw.tickets["TK-200"]["ticket"].update(id="TK-200", order_id="",
                                          text="Returning the tent, never used.")
    out = deliver(desk, "TK-200", order_id="")
    assert out["status"] == "deferred"               # found HO-102 via find_orders(cust-102)


@pytest.mark.parametrize("break_order", [
    lambda o: o["order"].pop("delivered_on"),
    lambda o: o["order"].update(delivered_on="next tuesday"),
    lambda o: o["order"].update(lines="L1"),
    lambda o: o["order"]["lines"]["L1"].update(paid="a lot"),
    lambda o: o["order"].pop("id"),
])
def test_unreadable_order_goes_to_a_person_never_a_crash(world, break_order, caplog):
    sw, desk = world
    break_order(sw.orders["HO-102"])
    with caplog.at_level(logging.WARNING, logger="halden"):
        out = deliver(desk, "TK-102")
    assert out["status"] == "handled" and "handed to a person" in out["summary"]
    assert tools_written(sw) == ["helpdesk_note", "helpdesk_set_status"]   # no money moved
    note = sw.writes[0][1]["text"]
    assert "could not be read" in note and "blake.diaz" not in note
    assert sw.writes[1][1]["status"] == "with_person"
    assert "42000" not in caplog.text and "blake.diaz" not in caplog.text


def test_unreadable_ticket_answer_goes_to_a_person(world):
    sw, desk = world
    sw.tickets["TK-300"] = {"ticket_id": "TK-300", "ticket": "not an object", "text": 42}
    out = deliver(desk, "TK-300", order_id="")
    assert out["status"] == "handled" and "handed to a person" in out["summary"]
    assert tools_written(sw) == ["helpdesk_note", "helpdesk_set_status"]


def test_rejected_only_when_not_even_the_hand_off_works(world):
    sw, desk = world
    sw.orders["HO-102"]["order"].pop("delivered_on")
    sw.fail_writes = True
    out = deliver(desk, "TK-102")
    assert out["status"] == "rejected" and "nothing done" in out["summary"]


def test_replacement_refused_out_of_stock_means_out_of_stock(world):
    sw, desk = world
    sw.tickets["TK-400"] = copy.deepcopy(sw.tickets["TK-102"])
    sw.tickets["TK-400"].update(ticket_id="TK-400",
                                text="The tent arrived with a torn seam, damaged on arrival.")
    sw.tickets["TK-400"]["ticket"]["id"] = "TK-400"
    sw.orders["HO-102"]["order"]["delivered_on"] = "2026-12-12"
    real = sw.answer

    def answer(tool, args):
        if tool == "payments_replacement":
            return envelope(tool, {"error": "out_of_stock"}, "error")
        return real(tool, args)
    sw.answer = answer
    out = deliver(desk, "TK-400")
    # Out of stock -> refund instead (R3); $420 is over the limit -> approval.
    assert out["status"] == "deferred" and "R3" in out["summary"]
