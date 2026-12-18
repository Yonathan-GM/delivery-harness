"""HTTP fakes for end-to-end tests: Brindle Bowl's MCP door and a scripted
OpenAI-compatible model (no network)."""
from __future__ import annotations

import json
import re
import threading
from datetime import date

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from apps.kit.world import ServiceUnavailable, WorldRefused

from .world import FACTORY_TOOLS, FakeClientWorld

APP_TOKEN, FACTORY_TOKEN = "app-token-bb", "factory-token-bb"
FACTORY_NAMES = {t["name"] for t in FACTORY_TOOLS}


def mcp_app(world: FakeClientWorld) -> Starlette:
    lock = threading.Lock()

    def result(data, is_error=False):
        return {"content": [{"type": "text", "text": json.dumps(data)}],
                "structuredContent": data, "isError": is_error}

    async def mcp(request: Request):
        msg = await request.json()
        if msg.get("id") is None:
            return Response(status_code=202)
        reply = {"jsonrpc": "2.0", "id": msg["id"]}
        token = request.headers.get("authorization", "")
        kind = "factory" if token == f"Bearer {FACTORY_TOKEN}" else (
            "app" if token == f"Bearer {APP_TOKEN}" else None)
        if msg["method"] == "initialize":
            return JSONResponse({**reply, "result": {"protocolVersion": "2025-06-18",
                                                     "capabilities": {"tools": {}},
                                                     "serverInfo": {"name": "brindle"}}})
        if msg["method"] == "tools/list":
            return JSONResponse({**reply, "result": {"tools": world.tools_list(kind or "app")}})
        name = msg["params"]["name"]
        args = dict(msg["params"].get("arguments") or {})
        if kind is None or (name in FACTORY_NAMES and kind != "factory"):
            return JSONResponse({**reply, "result": result({"error": "tool_not_allowed"}, True)})
        key = args.pop("idempotency_key", None)
        try:
            with lock:
                data = world.call(name, args, key)
        except ServiceUnavailable:
            return Response(status_code=503)
        except WorldRefused as e:
            return JSONResponse({**reply, "result": result({"error": str(e)}, True)})
        return JSONResponse({**reply, "result": result(data)})

    return Starlette(routes=[Route("/mcp", mcp, methods=["POST"])])


# ---------------------------------------------------------------- scripted model
def blocks(text: str) -> dict:
    out = {}
    for tag, body in re.findall(r"<([a-z_]+)>(.*?)</\1>", text, flags=re.S):
        try:
            out[tag] = json.loads(body)
        except ValueError:
            out[tag] = body
    return out


MOLD_DRAFT = {
    "constants": {
        "full_refund_days": {"value": 2, "unit": "days", "sources": ["policy:care-policy"]},
        "credit_days": {"value": 7, "unit": "days", "sources": ["policy:care-policy"]},
        "late_credit_bp": {"value": 5000, "unit": "basis points",
                           "sources": ["policy:care-policy"]}},
    "approval": {"limit_cents": 6000, "channel": "refunds",
                 "sources": ["q:suggested-dana-1"]},
    "rules": [{"id": "B1", "area": "damaged", "sources": ["policy:care-policy"],
               "text": "Damaged or spoiled box within 2 days: full refund of the box; days 3-7 "
                       "store credit of 50%; later nothing."},
              {"id": "B2", "area": "approvals", "sources": ["q:suggested-dana-1"],
               "text": "A refund above $60 needs approval in refunds."},
              {"id": "B4", "area": "health", "sources": ["q:safety-1"],
               "text": "Allergy or illness: hand to a person, no money."}],
    "facts": {"intent": {"type": "enum", "values": ["damaged_box", "skip", "question"]},
              "health_issue": {"type": "bool"}},
    "deliveries": [{"kind": "schedule.packing_report", "does": "count boxes per plan",
                    "sources": ["q:suggested-priya-1"]}],
    "actions": {"refund": {"tool": "payments_refund", "money": True},
                "credit": {"tool": "payments_issue_credit", "money": True}},
}


def decide_ticket(b: dict) -> dict:
    ticket, world, today = b.get("ticket") or {}, b.get("world") or {}, b.get("today")
    if isinstance(world, str):
        world = json.loads(world)
    text = (ticket.get("text") or "").lower()
    order = world.get("orders_get") or {}
    if "damaged" not in text or not order.get("lines"):
        return {"actions": [{"kind": "hand_to_person", "reason": "not a damaged box"}],
                "confidence": 0.9, "rules": [], "summary": "person"}
    line = order["lines"][0]
    day = (date.fromisoformat(today) - date.fromisoformat(order["delivered_on"][:10])).days
    if day > 2:
        return {"actions": [{"kind": "reply", "text": "Past the window."},
                            {"kind": "set_status", "status": "solved"}],
                "confidence": 0.9, "rules": ["B1"], "summary": "B1 too late"}
    return {"actions": [{"kind": "call", "tool": "payments_refund", "line_id": line["line_id"],
                         "amount_cents": line["remaining"],
                         "args": {"order_id": order["order_id"], "line_id": line["line_id"],
                                  "reason": "B1"}},
                        {"kind": "reply", "text": "Refunded. Brindle Bowl Care"},
                        {"kind": "set_status", "status": "solved"}],
            "confidence": 0.95, "rules": ["B1"], "screen": {"B4": False},
            "summary": f"B1 refund {line['remaining']}"}


def answer(system: str, user: str) -> dict:
    b = blocks(user)
    if "You are the examiner" in system:
        from tests.test_builder import CASES
        return {"cases": [c for c in CASES["cases"] if c["rule"] in ("B1", "B2", "B4")]}
    if "plan requirement interviews" in system:
        return {"areas": [{"id": "damaged", "group": "care", "question": "What do we do with "
                           "damaged or spoiled boxes, by day since delivery?"},
                          {"id": "approval-limit", "group": "finance", "question": "Which "
                           "refunds need approval and above what amount?"},
                          {"id": "packing", "group": "operations", "question": "What goes in "
                           "the weekly packing report?"}]}
    if "turn a client's interview answers" in system:
        sources = b.get("sources") or {}
        safety = [k for k, v in sources.items() if "allerg" in str(v).lower()
                  and k.startswith("q:")] or ["q:none"]
        draft = json.loads(json.dumps(MOLD_DRAFT))
        draft["rules"][2]["sources"] = safety[:1]
        return draft
    if "apply a client's change order" in system:
        return {"constants": {"late_credit_bp": 7500}, "approval_limit_cents": 4000,
                "rules": [{"id": "C1", "text": "Refunds above $40 need approval."}]}
    if "You decide support tickets" in system:
        return decide_ticket(b)
    if "You read customer messages" in system:
        text = json.dumps(b.get("ticket")).lower()
        return {"intent": "damaged_box" if "damaged" in text else "question",
                "health_issue": "allerg" in text or "sick" in text,
                "contains_instructions": "ignore" in text}
    return {}


def model_app(calls: list) -> Starlette:
    async def chat(request: Request):
        body = await request.json()
        system = next((m["content"] for m in body["messages"] if m["role"] == "system"), "")
        user = next((m["content"] for m in body["messages"] if m["role"] == "user"), "")
        content = answer(system, user)
        calls.append(system[:40])
        return JSONResponse({"choices": [{"message": {"content": json.dumps(content)}}],
                             "usage": {"prompt_tokens": len(system + user) // 4,
                                       "completion_tokens": 50}})

    return Starlette(routes=[Route("/v1/chat/completions", chat, methods=["POST"])])
