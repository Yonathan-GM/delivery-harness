"""Brindle Bowl: decision actions -> world tools."""


def to_call(action, subject, order_id):
    p = action.params
    if action.kind == "refund":
        return "payments_refund", {"order_id": p.get("order_id") or order_id,
                                   "line_id": action.line_id, "amount": action.amount_cents,
                                   "reason": ", ".join(action.rules)}
    if action.kind == "credit":
        return "payments_issue_credit", {"customer_id": p["customer_id"],
                                         "amount": action.amount_cents,
                                         "reason": ", ".join(action.rules)}
    return None
