"""Halden Trail returns policy as plain code. Pure: no I/O, no clock.

decide(facts, order, customer_history, virtual_now, policy) -> Decision

The numbers that change by season live in PolicyConfig. A new policy (the
holiday change order) is a new PolicyConfig in POLICIES, not new code.

Rounding: every fraction of a cent is rounded half up with integer maths
(see _div_round). Money is integer cents throughout.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .models import (Action, CustomerHistory, Decision, Facts, Line, Order, fmt_cents)

SIGNATURE = "Halden Trail Support"

RULE_NAMES = {
    "R1": "return window", "R2": "late returns", "R3": "defects", "R4": "final sale",
    "R5": "shipping", "R6": "refund cap", "R7": "incomplete returns", "R8": "gifts",
    "R9": "identification", "R10": "approval", "R11": "hand to a person", "R12": "kits",
}
HALDEN_ERRORS = ("defective", "damaged_on_arrival", "wrong_item")


@dataclass(frozen=True)
class PolicyConfig:
    version: str
    full_refund_days: int = 30
    # ((start_month, start_day), (end_month, end_day), days): deliveries in the
    # range (inclusive, any year) get `days` for a full refund instead.
    holiday_windows: tuple = ()
    late_window_end_day: int = 60
    defect_years: int = 1
    label_fee_cents: int = 800
    incomplete_deduction_bp: int = 1500       # R7, basis points of the item
    late_credit_bonus_bp: int = 0             # bonus on R2 store credit, after the label fee
    approval_limit_cents: int = 25000         # R10: strictly above waits for approval
    # The tools take channel names without '#' ("#refund-approvals" is channel_unknown).
    approval_channel: str = "refund-approvals"
    max_recent_returns: int = 3               # R11: more than this many -> person
    recent_days: int = 90

    def full_refund_days_for(self, delivered_on: date) -> int:
        md = (delivered_on.month, delivered_on.day)
        for start, end, days in self.holiday_windows:
            if tuple(start) <= md <= tuple(end):
                return days
        return self.full_refund_days


V1 = PolicyConfig(version="v1")
# The holiday change order: 45 days for deliveries Nov 15 - Dec 31, 10% bonus
# on late-return store credit after the label fee, approval limit $150.
V2 = PolicyConfig(version="v2", holiday_windows=(((11, 15), (12, 31), 45),),
                  late_credit_bonus_bp=1000, approval_limit_cents=15000)
POLICIES = {"v1": V1, "v2": V2}


# ---------------------------------------------------------------- helpers
def _div_round(num: int, den: int) -> int:
    """num / den rounded half up, for non-negative integers."""
    return (2 * num + den) // (2 * den)


def _bp(amount: int, bp: int) -> int:
    return _div_round(amount * bp, 10000)


def _add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # Feb 29
        return d.replace(year=d.year + years, day=28)


def _words(text: str) -> set[str]:
    out = set()
    for w in "".join(c.lower() if c.isalnum() else " " for c in text).split():
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.add(w)
    return out


def _rules(*groups) -> list[str]:
    seen: list[str] = []
    for g in groups:
        for r in g:
            if r not in seen:
                seen.append(r)
    return sorted(seen, key=lambda r: int(r[1:]))


def _policy_line(rules: list[str]) -> str:
    return "Policy: " + ", ".join(f"{r} ({RULE_NAMES[r]})" for r in rules) + "."


def _reply_text(sentences: list[str], rules: list[str]) -> str:
    body = " ".join(s for s in sentences if s)
    tail = f" {_policy_line(rules)}" if rules else ""
    return f"Hi,\n\n{body}{tail}\n\n{SIGNATURE}"


# ---------------------------------------------------------------- line selection
def select_lines(facts: Facts, order: Order) -> list[tuple[Line, list[str] | None]]:
    """Lines the customer is returning, each with the kit parts returned
    (None = the whole line). Empty list = unclear which item."""
    kept = set(facts.kept_item_mentions)
    mentions = set(facts.item_mentions) - kept
    chosen: list[tuple[Line, list[str] | None]] = []
    for line in order.lines:
        line_hit = bool(_words(line.name) & mentions) and not (_words(line.name) <= kept)
        parts = [p.name for p in line.kit_parts
                 if _words(p.name) & mentions and not _words(p.name) & kept]
        if line.kit_parts and parts and len(parts) < len(line.kit_parts):
            chosen.append((line, parts))
        elif line_hit or parts:
            chosen.append((line, None))
    if not chosen and len(order.lines) == 1:
        chosen = [(order.lines[0], None)]
    return chosen


def matches_order(facts: Facts, order: Order) -> bool:
    """Does the text name an item on this order? Used to pick among several orders."""
    mentions = set(facts.item_mentions)
    return any(_words(ln.name) & mentions or any(_words(p.name) & mentions for p in ln.kit_parts)
               for ln in order.lines)


def item_value(line: Line, parts: list[str] | None) -> tuple[int, list[str]]:
    """What the returned item is worth, before deductions. R12 for kit parts."""
    if not parts:
        return line.price_cents, []
    total_list = sum(p.list_price_cents for p in line.kit_parts)
    part_list = sum(p.list_price_cents for p in line.kit_parts if p.name in parts)
    return _div_round(line.price_cents * part_list, total_list), ["R12"]


def _remaining(line: Line) -> int:
    """R6: what was paid for the line, less what was already refunded or credited."""
    return max(0, line.price_cents - line.refunded_cents - line.credited_cents)


def _item_desc(line: Line, parts: list[str] | None) -> str:
    return f"{' and '.join(parts)} from the {line.name}" if parts else line.name


# ---------------------------------------------------------------- decide
def decide(facts: Facts, order: Order | None, customer_history: CustomerHistory,
           virtual_now: date, policy: PolicyConfig) -> Decision:
    # R11 reasons read from the text come before R9: an injury or a legal
    # threat goes to a person even when no order can be found.
    reasons = []
    if facts.injury_or_safety:
        reasons.append("injury or safety incident")
    if facts.legal_threat:
        reasons.append("legal threat")
    if order is None:
        return _hand_to_person(reasons, policy) if reasons else _ask_identification(policy)
    # R11 reasons that need the order.
    if order.open_dispute:
        reasons.append("open payment dispute")
    if customer_history.recent_returns is None:
        reasons.append(f"returns in the last {policy.recent_days} days could not be checked "
                       "(the help desk's answer was not readable)")
    elif customer_history.recent_returns > policy.max_recent_returns:
        reasons.append(f"{customer_history.recent_returns} returns in the last "
                       f"{policy.recent_days} days")
    if reasons:
        return _hand_to_person(reasons, policy)

    chosen = select_lines(facts, order)
    if not chosen:
        return _ask_which_item(order, policy)

    day = max(0, (virtual_now - order.delivered_on).days)  # delivery day = day 0
    if facts.condition in HALDEN_ERRORS:
        decision = _replacement_first(
            _halden_error(facts, order, chosen, day, virtual_now, policy), facts, order, policy)
    else:
        decision = _customer_return(facts, order, chosen, day, policy)
    return _credit_needs_customer(decision, order, policy)


def _replacement_first(decision: Decision, facts: Facts, order: Order,
                       policy: PolicyConfig) -> Decision:
    """Guard (R3): on our error (defective, damaged on arrival, wrong item) no money
    moves for a line before its replacement was tried (out of stock) or declined.
    Anything else goes to a person, with no money moved."""
    tried = set(facts.replacement_unavailable)
    early = [a for a in decision.actions + decision.held if a.kind in ("refund", "credit")
             and not facts.declines_replacement
             and (a.params.get("for_line") or a.line_id) not in tried]
    if not early:
        return decision
    rules = _rules(decision.rules, ["R3"])
    lines = ", ".join(sorted({a.params.get("for_line") or a.line_id or "-" for a in early}))
    note = (f"Stopped before any money moved on order {order.order_id}: a refund or credit was "
            f"about to be sent for line(s) {lines} before a replacement was tried or declined "
            "(R3: replacement first). Please check the ticket.")
    text = _reply_text(["Thanks for letting us know. A member of our team will look at this "
                        "personally and get back to you shortly."], [])
    return Decision(
        actions=[Action("note", rules=rules, params={"text": note}),
                 Action("reply", rules=rules, params={"text": text}),
                 Action("hand_to_person", rules=rules,
                        params={"reason": "refund before replacement (R3)"})],
        rules=rules, status="with_person", policy_version=policy.version,
        summary="handed to a person: refund before replacement was tried (R3 guard); "
                "with_person")


def _credit_needs_customer(decision: Decision, order: Order, policy: PolicyConfig) -> Decision:
    """credit_line needs the customer id. Without one, no credit_line is attempted
    (not even after an approval): a person takes the ticket, with a note saying
    what was decided."""
    credits = [a for a in decision.actions + decision.held if a.kind == "credit"]
    if not credits or credit_customer(order):
        return decision
    total = sum(a.amount_cents for a in credits)
    rules = decision.rules
    note = (f"Store credit of {fmt_cents(total)} is due on order {order.order_id} "
            f"({', '.join(rules)}), but no customer id was found on the order or the ticket, "
            "so credit_line was not attempted and nothing was sent. Decided outcome: "
            f"{decision.summary}. Please issue it by hand.")
    text = _reply_text(["Thanks for getting in touch. A member of our team will look at this "
                        "personally and get back to you shortly."], [])
    return Decision(
        actions=[Action("note", rules=rules, params={"text": note}),
                 Action("reply", rules=rules, params={"text": text}),
                 Action("hand_to_person", rules=rules,
                        params={"reason": "store credit due but no customer id"})],
        rules=rules, status="with_person", policy_version=policy.version,
        summary=f"handed to a person: store credit of {fmt_cents(total)} due but no customer "
                "id; credit_line not attempted; with_person")


def _ask_identification(policy: PolicyConfig) -> Decision:
    rules = ["R9"]
    text = _reply_text(["Thanks for getting in touch. To find your order we need the order "
                        "number or the email address the order was placed with. Could you "
                        "reply with one of them?"], rules)
    return Decision(
        actions=[Action("ask_customer", rules=rules, params={"text": text}),
                 Action("set_status", rules=rules, params={"status": "waiting_on_customer"})],
        rules=rules, status="waiting_on_customer", policy_version=policy.version,
        summary="asked for order number or order email (R9); waiting_on_customer")


def _ask_which_item(order: Order, policy: PolicyConfig) -> Decision:
    names = ", ".join(line.name for line in order.lines)
    text = _reply_text([f"Thanks for getting in touch. Which item from order {order.order_id} "
                        f"would you like to return ({names})?"], [])
    return Decision(
        actions=[Action("ask_customer", params={"text": text}),
                 Action("set_status", params={"status": "waiting_on_customer"})],
        rules=[], status="waiting_on_customer", policy_version=policy.version,
        summary="asked which item is being returned; waiting_on_customer")


def _hand_to_person(reasons: list[str], policy: PolicyConfig) -> Decision:
    rules = ["R11"]
    note = f"Handed to a person under R11: {'; '.join(reasons)}. No refund decision made."
    text = _reply_text(["Thanks for letting us know. A member of our team will look at this "
                        "personally and get back to you."], rules)
    return Decision(
        actions=[Action("note", rules=rules, params={"text": note}),
                 Action("reply", rules=rules, params={"text": text}),
                 Action("hand_to_person", rules=rules, params={"reason": "; ".join(reasons)})],
        rules=rules, status="with_person", policy_version=policy.version,
        summary=f"handed to a person (R11: {'; '.join(reasons)}); with_person")


def _decline(order: Order, declines: list[tuple[str, list[str]]], policy: PolicyConfig,
             extra_sentences: list[str] | None = None) -> Decision:
    rules = _rules(*[r for _, r in declines])
    sentences = (extra_sentences or []) + [s for s, _ in declines]
    text = _reply_text(sentences, rules)
    return Decision(
        actions=[Action("reply", rules=rules, params={"text": text}),
                 Action("set_status", rules=rules, params={"status": "solved"})],
        rules=rules, status="solved", policy_version=policy.version,
        summary=f"declined ({', '.join(rules)}); solved")


def _halden_error(facts, order, chosen, day, virtual_now, policy) -> Decision:
    if virtual_now > _add_years(order.delivered_on, policy.defect_years):
        return _decline(order, [("It is more than a year since delivery, so this is outside "
                                 "our one-year defect cover.", ["R3"])], policy)
    base_rules = ["R3", "R5"]
    actions: list[Action] = []
    sentences: list[str] = []
    money_lines = []
    for line, parts in chosen:
        desc = _item_desc(line, parts)
        if facts.declines_replacement or line.line_id in facts.replacement_unavailable:
            money_lines.append((line, parts))
        else:
            actions.append(Action("replacement", line.line_id, rules=base_rules,
                                  params={"item": desc}))
            sentences.append(f"We're sending you a replacement {desc}.")
    # R5: the original shipping is refunded on the order's shipping line (its own
    # refund_line / credit_line call and idempotency key). R6 caps item lines only.
    shipping_left = (max(0, order.shipping_fee_cents - order.shipping_refunded_cents)
                     if order.shipping_line_id else 0)
    money_actions = []
    for line, parts in money_lines:
        value, extra = item_value(line, parts)
        value, extra2 = _deduct_incomplete(value, facts, policy)
        capped = min(value, _remaining(line))
        rules = _rules(base_rules, extra, extra2, ["R6"] if capped < value else [])
        if capped <= 0:
            sentences.append(f"We have already refunded the full amount paid for your {line.name}.")
            continue
        shipping = shipping_left
        shipping_left = 0
        desc = _item_desc(line, parts)
        kind = "credit" if order.gift else "refund"
        if order.gift:
            rules = _rules(rules, ["R8"])
        money_actions.append(Action(kind, line.line_id, capped, rules,
                                    _money_params(kind, order, item=desc)))
        if shipping:
            # Same refund decision as its item (R10 compares the two together).
            money_actions.append(Action(kind, order.shipping_line_id, shipping, ["R5"],
                                        _money_params(kind, order, item="shipping",
                                                      for_line=line.line_id)))
        ship_txt = (f", including the {fmt_cents(shipping)} shipping fee" if shipping else "")
        if order.gift:
            sentences.append(f"We've issued {fmt_cents(capped + shipping)} in store credit "
                             f"for the {desc}{ship_txt}.")
        else:
            sentences.append(f"We've refunded {fmt_cents(capped + shipping)} for the {desc} to "
                             f"your original payment method{ship_txt}.")
    sentences.append("Your return label is free.")
    labels = [Action("label", line.line_id, rules=["R5"], params={"free": True})
              for line, _ in chosen]
    all_rules = _rules(base_rules, *[a.rules for a in money_actions])
    return _assemble(actions + money_actions, labels, sentences, all_rules, "solved", policy)


def credit_customer(order: Order) -> str:
    """Who store credit goes to: for a gift the recipient (R8: the ticket's customer),
    otherwise the order's customer."""
    if order.gift and order.gift_recipient_id:
        return order.gift_recipient_id
    return order.customer_id


def _money_params(kind: str, order: Order, **params) -> dict:
    """credit_line needs a customer id: the gift recipient or the order's customer."""
    if kind == "credit":
        params["customer"] = credit_customer(order)
    return params


def _deduct_incomplete(value: int, facts: Facts, policy: PolicyConfig) -> tuple[int, list[str]]:
    if not facts.missing_parts:
        return value, []
    return value - _bp(value, policy.incomplete_deduction_bp), ["R7"]


def _customer_return(facts, order, chosen, day, policy) -> Decision:
    declines: list[tuple[str, list[str]]] = []
    eligible = []
    for line, parts in chosen:
        if line.final_sale:
            declines.append((f"Your {line.name} was sold as final-sale, so it can't be returned "
                             "unless it is defective.", ["R4"]))
        else:
            eligible.append((line, parts))
    if eligible and facts.condition == "worn":
        for line, _ in eligible:
            declines.append((f"We can only take back your {line.name} unused and in original "
                             "condition, unless it is defective.", ["R1", "R3"]))
        eligible = []

    full_days = policy.full_refund_days_for(order.delivered_on)
    if eligible and day > policy.late_window_end_day:
        for line, _ in eligible:
            declines.append((f"It has been {day} days since delivery of your {line.name}, past our "
                             f"{policy.late_window_end_day}-day limit for returns.", ["R2"]))
        eligible = []
    if not eligible:
        return _decline(order, declines, policy)

    late = day > full_days
    pref = facts.preferred_remedy
    if order.gift:
        mode, mode_rules = "credit", (["R8", "R2"] if late else ["R8", "R1"])
    elif late:
        mode = {"credit": "credit", "exchange": "exchange"}.get(pref, "offer")
        mode_rules = ["R2"]
    else:
        mode = {"credit": "credit", "exchange": "exchange"}.get(pref, "refund")
        mode_rules = ["R1"]

    # Amounts per line: R12 value, R7 deduction, R6 cap, then the R5 label fee once.
    fee_left = policy.label_fee_cents
    priced = []
    for line, parts in eligible:
        value, extra = item_value(line, parts)
        value, extra2 = _deduct_incomplete(value, facts, policy)
        capped = min(value, _remaining(line))
        rules = _rules(mode_rules, ["R5"], extra, extra2, ["R6"] if capped < value else [])
        if capped <= 0:
            declines.append((f"We have already refunded the full amount paid for your {line.name}.", ["R6"]))
            continue
        fee = min(fee_left, capped) if mode != "exchange" else 0
        fee_left -= fee
        amount = capped - fee
        if mode in ("credit", "offer") and late and policy.late_credit_bonus_bp:
            amount += _bp(amount, policy.late_credit_bonus_bp)
        priced.append((line, parts, amount, fee, rules))
    if not priced:
        return _decline(order, declines, policy)

    decline_rules = [r for _, r in declines]
    decline_sentences = [s for s, _ in declines]
    fee_total = policy.label_fee_cents - fee_left

    if mode == "offer":
        rules = _rules(*[p[4] for p in priced], *decline_rules)
        sentences = list(decline_sentences)
        for line, parts, amount, fee, _ in priced:
            sentences.append(f"It has been {day} days since delivery of your {_item_desc(line, parts)}, "
                             f"past the {full_days}-day refund window, so we can't refund it. "
                             f"We can offer {fmt_cents(amount)} in store credit (after the "
                             f"{fmt_cents(policy.label_fee_cents)} return label fee) or an "
                             "exchange. Just reply with your choice.")
        text = _reply_text(sentences, rules)
        offers = {line.line_id: amount for line, _, amount, _, _ in priced}
        return Decision(
            actions=[Action("reply", rules=rules, params={"text": text, "offer_credit": offers}),
                     Action("set_status", rules=rules, params={"status": "waiting_on_customer"})],
            rules=rules, status="waiting_on_customer", policy_version=policy.version,
            summary="offered store credit " + ", ".join(fmt_cents(a) for a in offers.values())
                    + f" or an exchange ({', '.join(rules)}); waiting_on_customer")

    if mode == "exchange":
        skus = {line.line_id: exchange_sku(facts, line) for line, *_ in priced}
        if not all(skus.values()):
            return _ask_exchange_sku(priced, decline_rules, decline_sentences, policy)

    actions: list[Action] = []
    sentences = list(decline_sentences)
    for line, parts, amount, fee, rules in priced:
        desc = _item_desc(line, parts)
        if mode == "exchange":
            actions.append(Action("exchange", line.line_id, rules=rules,
                                  params={"item": desc, "sku": skus[line.line_id]}))
            sentences.append(f"We've set up an exchange for the {desc}.")
        elif mode == "credit":
            actions.append(Action("credit", line.line_id, amount, rules,
                                  _money_params("credit", order, item=desc)))
            sentences.append(f"We've issued {fmt_cents(amount)} in store credit for the {desc}.")
        else:
            actions.append(Action("refund", line.line_id, amount, rules, {"item": desc}))
            sentences.append(f"We've refunded {fmt_cents(amount)} for the {desc} to your "
                             "original payment method.")
    if fee_total:
        sentences.append(f"The {fmt_cents(fee_total)} return label fee has been deducted.")
    sentences.append("Your return label is on its way.")
    # One label per returned line; the $8 fee was deducted once above (R5).
    labels = [Action("label", line.line_id, rules=["R5"], params={"free": False})
              for line, *_ in priced]
    rules = _rules(*[p[4] for p in priced], *decline_rules)
    return _assemble(actions, labels, sentences, rules, "solved", policy)


def exchange_sku(facts: Facts, line: Line) -> str | None:
    """The sku to send in an exchange: one the customer names, or the line's own sku
    when they ask for the same item again. None: we must ask (payments_exchange
    needs a sku). This is a default, marked as such in the mold."""
    if facts.exchange_sku:
        return facts.exchange_sku
    if facts.same_item_exchange and line.sku:
        return line.sku
    return None


def _ask_exchange_sku(priced, decline_rules, decline_sentences, policy) -> Decision:
    rules = _rules(*[p[4] for p in priced], *decline_rules)
    names = " and ".join(_item_desc(line, parts) for line, parts, *_ in priced)
    sentences = list(decline_sentences) + [
        f"We're happy to exchange your {names}. Which item would you like instead? Please "
        "reply with the size and colour, or the product code (SKU), and we'll send it out."]
    text = _reply_text(sentences, rules)
    return Decision(
        actions=[Action("reply", rules=rules, params={"text": text}),
                 Action("set_status", rules=rules, params={"status": "waiting_on_customer"})],
        rules=rules, status="waiting_on_customer", policy_version=policy.version,
        summary=f"offered an exchange; asked which item (no sku given) ({', '.join(rules)}); "
                "waiting_on_customer")


def _assemble(actions: list[Action], labels: list[Action], sentences: list[str],
              rules: list[str], status: str, policy: PolicyConfig) -> Decision:
    """Add labels, reply and status; hold everything behind R10 if any single
    refund or credit is above the approval limit. A shipping refund belongs to its
    item's refund (one decision, sent as two refund_line calls)."""
    money = [a for a in actions if a.kind in ("refund", "credit")]
    per_item: dict[str, int] = {}
    for a in money:
        key = a.params.get("for_line") or a.line_id or ""
        per_item[key] = per_item.get(key, 0) + a.amount_cents
    over = [k for k, total in per_item.items() if total > policy.approval_limit_cents]
    if not over:
        text = _reply_text(sentences, rules)
        acts = labels + actions + [Action("reply", rules=rules, params={"text": text}),
                                   Action("set_status", rules=rules, params={"status": status})]
        return Decision(actions=acts, rules=rules, status=status, policy_version=policy.version,
                        summary=_summary(money, actions, rules, status))

    rules = _rules(rules, ["R10"])
    text = _reply_text(sentences, rules)
    total = sum(a.amount_cents for a in money)
    detail = "; ".join(f"{a.kind} {fmt_cents(a.amount_cents)} on line {a.line_id} "
                       f"({', '.join(a.rules)})" for a in money)
    summary = (f"Approval needed (R10: above {fmt_cents(policy.approval_limit_cents)}): {detail}.")
    held = labels + actions + [Action("reply", rules=rules, params={"text": text}),
                               Action("set_status", rules=rules, params={"status": status})]
    now = [Action("request_approval", amount_cents=total, rules=["R10"],
                  params={"channel": policy.approval_channel, "summary": summary}),
           Action("note", rules=["R10"], params={"text": summary + " Waiting in "
                                                 + policy.approval_channel + "."})]
    return Decision(actions=now, held=held, rules=rules, status=status,
                    policy_version=policy.version,
                    summary=f"approval requested for {fmt_cents(total)} "
                            f"({', '.join(rules)}); deferred")


def _summary(money, actions, rules, status) -> str:
    parts = [f"{a.kind} {fmt_cents(a.amount_cents)}" for a in money]
    parts += [a.kind for a in actions if a.kind not in ("refund", "credit")]
    return f"{', '.join(parts) or 'no action'} ({', '.join(rules)}); {status}"
