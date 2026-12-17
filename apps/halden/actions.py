"""Halden Trail: each decision action -> one world call (the product's actions.py).

The kit (apps/kit/desk.py) adds the idempotency key, skips calls already done,
and checks money answers; this module only says which tool and which arguments.
"""
from __future__ import annotations

from apps.kit.world import WorldRefused


def call(world, a, ticket_id: str, order_id: str | None, key: str):
    """(tool, result) for action `a` on Halden's world (canonical HttpWorld methods)."""
    w, p = world, a.params
    reason = ", ".join(a.rules)
    if a.kind == "refund":  # one line per call (a shipping refund is its own line)
        return "payments_refund", w.payments_refund(order_id, a.line_id, a.amount_cents,
                                                    key, reason=reason)
    if a.kind == "credit":
        return "payments_credit", w.payments_credit(order_id, a.line_id, a.amount_cents,
                                                    p.get("customer", ""), key, reason=reason)
    if a.kind == "exchange":
        return "payments_exchange", w.payments_exchange(order_id, a.line_id, p["sku"], key)
    if a.kind == "replacement":
        try:
            return "payments_replacement", w.payments_replacement(order_id, a.line_id, key)
        except WorldRefused as e:   # world 2.0.0 refuses with out_of_stock
            if "out_of_stock" in str(e).lower():
                return "payments_replacement", {"ok": False, "out_of_stock": True}
            raise
    if a.kind == "label":  # one per returned line
        return "payments_label", w.payments_label(order_id, a.line_id, p["free"], key)
    if a.kind == "request_approval":
        # subject = the ticket id; reason names the rules (the summary does).
        return "teamchat_request_approval", w.teamchat_request_approval(
            p["channel"], ticket_id, a.amount_cents, p["summary"], key)
    if a.kind in ("reply", "ask_customer"):
        return "helpdesk_reply", w.helpdesk_reply(ticket_id, p["text"], key)
    if a.kind == "note":
        return "helpdesk_note", w.helpdesk_note(ticket_id, p["text"], key)
    if a.kind == "set_status":
        return "helpdesk_set_status", w.helpdesk_set_status(ticket_id, p["status"], key)
    if a.kind == "hand_to_person":
        return "helpdesk_set_status", w.helpdesk_set_status(ticket_id, "with_person", key)
    raise ValueError(f"no world call for {a.kind}")
