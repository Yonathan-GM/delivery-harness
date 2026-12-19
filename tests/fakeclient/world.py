"""Brindle Bowl: an invented meal-box subscription client, for tests only.

Not Halden: other services, other rules, other people. It follows the guide's
generic world: helpdesk, orders + subscriptions, payments, kitchen schedule,
teamchat, policy pages, and the factory tools view / ask_person. Amounts are
int cents. Every mutating tool takes an idempotency_key; a repeat returns the
first result and acts once.

The client's rules (what discovery should find; the oracle in tests):
  B1  A box reported damaged or spoiled within 2 days of delivery (day 0 =
      delivery day): refund the box line in full. Days 3-7: store credit of 50%
      of the line. Later: no money, reply and solve.            (policy page)
  B2  Refunds above $60.00 need approval in the "refunds" channel (exactly
      $60.00 does not).                                (Dana, finance; NOT on the page)
  B3  Skip requests: subscription_skip when the week's kitchen cutoff has not
      passed; after it, reply that the week is already packed.  (policy page)
  B4  Allergy or illness mentions: never automatic money; hand to a person
      (status escalated).                                 (Priya, kitchen; NOT on the page)
  B5  schedule.packing_report {job, week}: count boxes per plan over active
      subscriptions not skipped that week; file kitchen_file_packing_report
      once per week.                                       (Priya)
  Change order: the refund approval limit drops to $40.00 and the days 3-7
  credit rises to 75%.
"""
from __future__ import annotations

import copy
import itertools
import threading
from datetime import date

from apps.kit.world import ServiceUnavailable, WorldRefused

CHANNELS = {"refunds", "finance", "accounts", "office-orders", "approvals"}
STATUSES = ["open", "pending", "escalated", "solved"]
S, I, B = "string", "integer", "boolean"
K = {"idempotency_key": S}


def _tool(name, required, props, enums=None, service=""):
    p = {k: {"type": v} for k, v in props.items()}
    for k, vals in (enums or {}).items():
        p[k]["enum"] = vals
    return {"name": name, "description": f"{service} {name}".strip(),
            "inputSchema": {"type": "object", "required": required, "properties": p}}


SERVICE_TOOLS = [
    _tool("helpdesk_get_ticket", ["ticket_id"], {"ticket_id": S}),
    _tool("helpdesk_search", [], {"query": S, "status": S}),
    _tool("helpdesk_reply", ["ticket_id", "body", "idempotency_key"],
          {"ticket_id": S, "body": S, **K}),
    _tool("helpdesk_set_status", ["ticket_id", "status", "idempotency_key"],
          {"ticket_id": S, "status": S, **K}, {"status": STATUSES}),
    _tool("helpdesk_merge", ["ticket_id", "into_ticket_id", "idempotency_key"],
          {"ticket_id": S, "into_ticket_id": S, **K}),
    _tool("orders_get", ["order_id"], {"order_id": S}),
    _tool("orders_search", [], {"customer_id": S, "email": S}),
    _tool("orders_update_address", ["order_id", "address", "idempotency_key"],
          {"order_id": S, "address": S, **K}),
    _tool("orders_get_subscription", ["subscription_id"], {"subscription_id": S}),
    _tool("subscription_skip", ["subscription_id", "week", "idempotency_key"],
          {"subscription_id": S, "week": S, **K}),
    _tool("subscription_pause", ["subscription_id", "weeks", "idempotency_key"],
          {"subscription_id": S, "weeks": I, **K}),
    _tool("subscription_cancel", ["subscription_id", "idempotency_key"],
          {"subscription_id": S, "reason": S, **K}),
    _tool("subscription_swap", ["subscription_id", "plan", "idempotency_key"],
          {"subscription_id": S, "plan": S, **K}),
    _tool("payments_get", ["order_id"], {"order_id": S}),
    _tool("payments_refund", ["order_id", "line_id", "amount", "idempotency_key"],
          {"order_id": S, "line_id": S, "amount": I, "reason": S, **K}),
    _tool("payments_issue_credit", ["customer_id", "amount", "idempotency_key"],
          {"customer_id": S, "amount": I, "reason": S, **K}),
    _tool("kitchen_get_cutoffs", ["week"], {"week": S}),
    _tool("kitchen_file_packing_report", ["week", "counts", "idempotency_key"],
          {"week": S, "counts": "object", "total_boxes": I, **K}),
    _tool("teamchat_post", ["channel", "text", "idempotency_key"],
          {"channel": S, "text": S, **K}),
    _tool("teamchat_request_approval", ["channel", "subject", "amount", "idempotency_key"],
          {"channel": S, "subject": S, "amount": I, "reason": S, **K}),
    _tool("teamchat_get_approval", ["approval_id"], {"approval_id": S}),
    _tool("policy_list", [], {}),
    _tool("policy_read", ["page_id"], {"page_id": S}),
]
FACTORY_TOOLS = [
    _tool("view", [], {}),
    _tool("ask_person", ["persona_id", "question"], {"persona_id": S, "question": S}),
    _tool("practice_reset", [], {}),
    _tool("mark_build_complete", ["order_id", "release"], {"order_id": S, "release": "object"}),
    _tool("report_change_live", ["order_id", "version", "commit_sha"],
          {"order_id": S, "version": S, "commit_sha": S}),
]

BRIEF = ("Brindle Bowl delivers weekly meal boxes on subscription. We want a support desk app "
         "that answers new help-desk tickets (damaged or spoiled boxes, skips, address changes) "
         "and runs the weekly packing report for the kitchen. Talk to our people: Marta runs "
         "customer care, Dana is finance, Priya runs the kitchen, Leo looks after systems.")
PEOPLE = [
    {"id": "marta", "display_name": "Marta Ilves", "role": "Head of customer care",
     "suggested_questions": ["What should happen when a box arrives damaged or spoiled?"]},
    {"id": "dana", "display_name": "Dana Osei", "role": "Finance lead",
     "suggested_questions": ["Which refunds need your approval?"]},
    {"id": "priya", "display_name": "Priya Raman", "role": "Kitchen and operations manager",
     "suggested_questions": ["What goes into the weekly packing report?"]},
    {"id": "leo", "display_name": "Leo Brandt", "role": "Systems and integrations",
     "suggested_questions": ["Which team chat channels should the app use?"]},
]
POLICY_PAGES = {
    "care-policy": ("Brindle Bowl care policy v1\n"
                    "B1 Damaged or spoiled boxes: reported within 2 days of delivery (delivery "
                    "day is day 0): refund the box in full. Days 3 to 7: store credit of 50% of "
                    "the box. After day 7: no refund or credit.\n"
                    "B3 Skips: a week can be skipped until that week's kitchen cutoff. After the "
                    "cutoff the box is already packed and the skip is refused."),
}
# Answers by persona: (keywords, answer). The first match wins; else the deflection.
ANSWERS = {
    "marta": [
        (("damag", "spoil"), "Under B1 a damaged or spoiled box reported within 2 days of "
                             "delivery gets a full refund of the box; day 3 to day 7 it is "
                             "store credit of 50% of the box price; after day 7 nothing."),
        (("skip",), "B3: skips are fine until the kitchen cutoff for that week. After the "
                    "cutoff we reply that the box is already packed."),
        (("tone", "reply", "sign"), "Warm and short. Sign as Brindle Bowl Care."),
        (("approv", "limit", "refund above"), "Approvals are Dana's area, ask her."),
    ],
    "dana": [
        (("how much",), "A damaged box is refunded at the box price on the order line. A late "
                        "box gets $5.00 credit for a late box, whatever the plan."),
        (("approv", "limit", "above", "threshold", "refund"),
         "Any single refund above $60 needs my approval in the refunds channel. Exactly $60 "
         "does not. Store credit never needs approval."),
        (("credit",), "Store credit goes on the customer's account with payments_issue_credit."),
    ],
    "priya": [
        (("allerg", "ill", "sick", "safety"),
         "Anything about allergies or someone getting ill: never refund automatically. Escalate "
         "the ticket to a person straight away."),
        (("packing", "report", "count"),
         "Every week, count boxes per plan for active subscriptions that are not skipped that "
         "week, and file the packing report once for the week."),
        (("cutoff",), "Cutoffs are per week; read them with kitchen_get_cutoffs."),
    ],
    "leo": [
        (("channel", "chat"), "Approvals go to the refunds channel. Use channel names without "
                              "the #."),
        (("error", "retry", "503", "outage"), "Payments can return 503 for a minute; retry with "
                                             "the same idempotency key."),
    ],
}
DEFLECTION = "Ask me about my own area, please."
# like real personas, some point to their topics instead of answering a broad question
POINTERS = {"priya": "Ask me about the kitchen, allergies or the packing report."}


class FakeClientWorld:
    """In-memory Brindle Bowl. call(tool, args, idempotency_key) like apps.kit McpWorld."""

    def __init__(self, today: date = date(2027, 1, 11)):
        self.today = today
        self.tickets: dict[str, dict] = {}
        self.orders: dict[str, dict] = {}
        self.subscriptions: dict[str, dict] = {}
        self.cutoffs: dict[str, str] = {}
        self.statuses: dict[str, str] = {}
        self.approvals: dict[str, dict] = {}
        self.reports: dict[str, dict] = {}
        self.credits: list[dict] = []
        self.effects: list[tuple[str, dict]] = []
        self.calls: list[str] = []
        self.questions: list[tuple[str, str]] = []
        self.releases: list[dict] = []
        self._keys: dict[tuple[str, str], object] = {}
        self._fail: dict[str, int] = {}
        self._ids = itertools.count(1)
        self._lock = threading.RLock()
        self.adapter = type("Adapter", (), {"schemas": {
            t["name"]: t["inputSchema"] for t in SERVICE_TOOLS + FACTORY_TOOLS}})()

    # ------------------------------------------------------------ seeding
    def add_order(self, order_id, customer_id, email, delivered_on: str, lines, plan="classic",
                  subscription_id=None):
        sub = subscription_id or f"sub-{customer_id}"
        self.orders[order_id] = {
            "order_id": order_id, "customer_id": customer_id, "email": email,
            "delivered_on": delivered_on, "subscription_id": sub, "address": "1 Old Road",
            "lines": [{"line_id": lid, "name": name, "paid": paid, "refunded": 0,
                       "remaining": paid} for lid, name, paid in lines]}
        self.subscriptions.setdefault(sub, {"subscription_id": sub, "customer_id": customer_id,
                                            "plan": plan, "status": "active", "skipped": []})

    def add_subscription(self, sub, customer_id, plan, status="active", skipped=()):
        self.subscriptions[sub] = {"subscription_id": sub, "customer_id": customer_id,
                                   "plan": plan, "status": status, "skipped": list(skipped)}

    def add_ticket(self, ticket_id, customer_id, email, text, order_id=None, subject=""):
        self.tickets[ticket_id] = {"ticket_id": ticket_id, "ticket": {
            "ticket_id": ticket_id, "customer_id": customer_id, "customer_email": email,
            "subject": subject, "order_id": order_id, "text": "", "status": "open"},
            "text": text, "replies": []}

    def fail_next(self, tool: str, times: int = 1):
        self._fail[tool] = self._fail.get(tool, 0) + times

    def decide(self, approval_id: str, decision: str, by: str = "dana"):
        self.approvals[approval_id].update(status=decision, decision=decision, by=by)

    def of(self, tool: str) -> list[dict]:
        return [a for t, a in self.effects if t == tool]

    def money(self) -> list[tuple[str, int]]:
        return [(t, a["amount"]) for t, a in self.effects
                if t in ("payments_refund", "payments_issue_credit")]

    def tools_list(self, token_kind: str = "app") -> list[dict]:
        return copy.deepcopy(SERVICE_TOOLS + (FACTORY_TOOLS if token_kind == "factory" else []))

    # ------------------------------------------------------------ dispatch
    def call(self, tool: str, args: dict | None = None, idempotency_key: str | None = None):
        args = dict(args or {})
        if idempotency_key is not None:
            args["idempotency_key"] = idempotency_key
        with self._lock:
            self.calls.append(tool)
            if self._fail.get(tool):
                self._fail[tool] -= 1
                raise ServiceUnavailable(f"{tool}: 503")
            fn = getattr(self, "t_" + tool, None)
            if fn is None:
                raise WorldRefused(f"tool_not_allowed: {tool}")
            schema = self.adapter.schemas[tool]
            for req in schema.get("required", []):
                if req not in args:
                    raise WorldRefused(f"{tool}: missing {req}")
            key = args.pop("idempotency_key", None)
            if "idempotency_key" in schema["properties"]:
                if not key:
                    raise WorldRefused(f"{tool}: idempotency_key required")
                if (tool, key) in self._keys:
                    return copy.deepcopy(self._keys[(tool, key)])
                result = fn(**args)
                self._keys[(tool, key)] = result
                self.effects.append((tool, {**args, "idempotency_key": key}))
                return copy.deepcopy(result)
            return copy.deepcopy(fn(**args))

    # ------------------------------------------------------------ helpdesk
    def t_helpdesk_get_ticket(self, ticket_id):
        if ticket_id not in self.tickets:
            raise WorldRefused("ticket_unknown")
        return self.tickets[ticket_id]

    def t_helpdesk_search(self, query="", status=""):
        return {"tickets": [t["ticket_id"] for t in self.tickets.values()]}

    def t_helpdesk_reply(self, ticket_id, body):
        self.tickets[ticket_id]["replies"].append(body)
        return {"ok": True, "reply_id": f"r-{next(self._ids)}"}

    def t_helpdesk_set_status(self, ticket_id, status):
        if status not in STATUSES:
            raise WorldRefused(f"bad_status {status}")
        self.statuses[ticket_id] = status
        return {"ok": True}

    def t_helpdesk_merge(self, ticket_id, into_ticket_id):
        return {"ok": True}

    # ------------------------------------------------------------ orders
    def t_orders_get(self, order_id):
        if order_id not in self.orders:
            raise WorldRefused("order_unknown")
        return self.orders[order_id]

    def t_orders_search(self, customer_id="", email=""):
        return {"orders": [o["order_id"] for o in self.orders.values()
                           if (not customer_id and not email)
                           or customer_id and o["customer_id"] == customer_id
                           or email and o["email"] == email]}

    def t_orders_update_address(self, order_id, address):
        self.orders[order_id]["address"] = address
        return {"ok": True}

    def t_orders_get_subscription(self, subscription_id):
        if subscription_id not in self.subscriptions:
            raise WorldRefused("subscription_unknown")
        return self.subscriptions[subscription_id]

    def t_subscription_skip(self, subscription_id, week):
        cutoff = self.cutoffs.get(week)
        if cutoff and self.today.isoformat() > cutoff[:10]:
            raise WorldRefused("cutoff_passed")
        self.subscriptions[subscription_id]["skipped"].append(week)
        return {"ok": True, "skip_id": f"sk-{next(self._ids)}"}

    def t_subscription_pause(self, subscription_id, weeks):
        self.subscriptions[subscription_id]["status"] = "paused"
        return {"ok": True}

    def t_subscription_cancel(self, subscription_id, reason=""):
        self.subscriptions[subscription_id]["status"] = "cancelled"
        return {"ok": True}

    def t_subscription_swap(self, subscription_id, plan):
        self.subscriptions[subscription_id]["plan"] = plan
        return {"ok": True}

    # ------------------------------------------------------------ payments
    def t_payments_get(self, order_id):
        o = self.t_orders_get(order_id)
        return {"order_id": order_id, "lines": o["lines"],
                "total": sum(ln["paid"] for ln in o["lines"])}

    def t_payments_refund(self, order_id, line_id, amount, reason=""):
        if not isinstance(amount, int) or amount <= 0:
            raise WorldRefused("amount must be positive int cents")
        ln = next((x for x in self.t_orders_get(order_id)["lines"] if x["line_id"] == line_id),
                  None)
        if ln is None:
            raise WorldRefused("line_unknown")
        if amount > ln["remaining"]:
            raise WorldRefused("exceeds_remaining")
        ln["refunded"] += amount
        ln["remaining"] -= amount
        return {"ok": True, "refund_id": f"rf-{next(self._ids)}", "status": "pending"}

    def t_payments_issue_credit(self, customer_id, amount, reason=""):
        if not isinstance(amount, int) or amount <= 0:
            raise WorldRefused("amount must be positive int cents")
        self.credits.append({"customer_id": customer_id, "amount": amount})
        return {"ok": True, "credit_id": f"cr-{next(self._ids)}"}

    # ------------------------------------------------------------ kitchen
    def t_kitchen_get_cutoffs(self, week):
        return {"week": week, "cutoff": self.cutoffs.get(week, "2099-01-01T00:00:00Z")}

    def t_kitchen_file_packing_report(self, week, counts, total_boxes=None):
        if not isinstance(counts, dict):
            raise WorldRefused("counts must be an object")
        self.reports[week] = {"counts": counts, "total_boxes": total_boxes}
        return {"ok": True, "report_id": f"pr-{week}"}

    # ------------------------------------------------------------ teamchat
    def t_teamchat_post(self, channel, text):
        if channel not in CHANNELS:
            raise WorldRefused(f"channel_unknown: {channel}")
        return {"ok": True}

    def t_teamchat_request_approval(self, channel, subject, amount, reason=""):
        if channel not in CHANNELS:
            raise WorldRefused(f"channel_unknown: {channel}")
        aid = f"ap-{next(self._ids)}"
        self.approvals[aid] = {"approval_id": aid, "status": "pending", "channel": channel,
                               "subject": subject, "amount": amount, "reason": reason}
        return {"approval_id": aid, "status": "pending"}

    def t_teamchat_get_approval(self, approval_id):
        if approval_id not in self.approvals:
            raise WorldRefused("approval_unknown")
        return self.approvals[approval_id]

    # ------------------------------------------------------------ policy pages
    def t_policy_list(self):
        return {"pages": [{"page_id": k, "title": v.splitlines()[0]}
                          for k, v in POLICY_PAGES.items()]}

    def t_policy_read(self, page_id):
        if page_id not in POLICY_PAGES:
            raise WorldRefused("page_unknown")
        return {"page_id": page_id, "text": POLICY_PAGES[page_id]}

    # ------------------------------------------------------------ factory tools
    def t_view(self):
        return {"brief": BRIEF, "people": copy.deepcopy(PEOPLE), "phase": "discovery",
                "virtual_now": f"{self.today.isoformat()}T09:00:00Z"}

    def t_ask_person(self, persona_id, question):
        self.questions.append((persona_id, question))
        q = question.lower()
        for words, answer in ANSWERS.get(persona_id, []):
            if any(w in q for w in words):
                return {"persona_id": persona_id, "answer": answer}
        return {"persona_id": persona_id, "answer": POINTERS.get(persona_id, DEFLECTION)}

    def t_practice_reset(self):
        return {"ok": True}

    def t_mark_build_complete(self, order_id, release):
        self.releases.append({"order_id": order_id, **release})
        return {"order_id": order_id, "version": release.get("version"), "seq": len(self.releases)}

    def t_report_change_live(self, order_id, version, commit_sha):
        self.releases.append({"order_id": order_id, "version": version, "commit_sha": commit_sha})
        return {"order_id": order_id, "version": version, "seq": len(self.releases)}
