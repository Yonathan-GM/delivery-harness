"""Brindle Bowl policy (hand-written reference for tests). Pure: no I/O."""
from datetime import date

SIGN = "Brindle Bowl Care"


def _day(ctx, order):
    return (date.fromisoformat(ctx["today"]) - date.fromisoformat(order["delivered_on"][:10])).days


def _reply(text, status="solved", rules=()):
    return [{"kind": "reply", "rules": list(rules), "params": {"text": f"{text}\n\n{SIGN}"}},
            {"kind": "set_status", "rules": list(rules), "params": {"status": status}}]


def decide(facts, ctx, cfg):
    if facts.get("health_issue") or facts.get("injury_or_safety"):
        return {"actions": [{"kind": "note", "rules": ["B4"], "params": {"text": "Health issue: person please."}},
                            {"kind": "hand_to_person", "rules": ["B4"], "params": {}}],
                "summary": "B4 health issue: with person"}
    order = ctx["world"].get("orders_get")
    if facts.get("intent") == "damaged_box" and isinstance(order, dict) and "lines" in order:
        line = order["lines"][0]
        day = _day(ctx, order)
        if day <= cfg["full_refund_days"]:
            acts = [{"kind": "refund", "line_id": line["line_id"], "amount_cents": line["remaining"],
                     "rules": ["B1"], "params": {"order_id": order["order_id"]}}]
            return {"actions": acts + _reply("We refunded your box.", rules=["B1"]),
                    "summary": f"B1 refund {line['remaining']}"}
        if day <= cfg["credit_days"]:
            amount = line["paid"] * cfg["late_credit_bp"] // 10000
            acts = [{"kind": "credit", "line_id": line["line_id"], "amount_cents": amount,
                     "rules": ["B1"], "params": {"customer_id": order["customer_id"]}}]
            return {"actions": acts + _reply("We added store credit.", rules=["B1"]),
                    "summary": f"B1 credit {amount}"}
        return {"actions": _reply("Sorry, this is past our 7 day window.", rules=["B1"]),
                "summary": "B1 too late"}
    return {"actions": [{"kind": "hand_to_person", "params": {}}], "summary": "with person"}


def run_job(job, ctx, cfg):
    return {"actions": [], "summary": f"{job}: nothing"}
