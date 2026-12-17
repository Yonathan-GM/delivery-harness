"""Halden Trail refund desk: one version = one process serving
POST /deliver and GET /health (the front door's router forwards to it).

Deliveries handled:
- ticket.created   read ticket -> facts -> order -> history -> decide -> run actions.
                   Above the approval limit (R10): request approval, note, "deferred".
- approval.decided approved: run the held actions (refund/credit, reply, solved).
                   rejected: note + hand to a person. Duplicates change nothing
                   (deduped on approval_id; the front door also dedupes webhook-ids).
                   Arrives as a deliver or as a world webhook; one that comes before
                   its approval is saved is kept and applied once it is.
- refund.settled   world webhook: recorded (refund_id, order, amount, status).
- Backup: after a delivery, pending approvals requested 25+ virtual minutes ago
  are checked with teamchat_get_approval (the webhook may never come).

Execution, approvals, the backup poll and the HTTP service are the kit's
(apps/kit/desk.py, apps/kit/service.py); the world calls per action are in
actions.py; the rules are in policy.py.

Exactly once: every world call that changes something carries a deterministic
idempotency key, and finished calls are recorded in the shared state so a
retry or a newer version skips them. Money keys are ticket + line + action;
communication keys also carry the customer message they answer.
"""
from __future__ import annotations

import hashlib
import logging
import os
import time
from collections import Counter
from datetime import date
from pathlib import Path

from starlette.applications import Starlette

from apps.kit.desk import (APPROVAL_POLL_MINUTES, DATA_ERRORS, BadRequest, BaseDesk,  # noqa: F401
                           UnclearAnswer, outcome_of as _outcome)
from apps.kit.service import create_service

from . import actions
from .models import (LINE_KEYED_KINDS, MONEY_KINDS, Action, CustomerHistory, Decision, Facts,
                     Order, fmt_cents)
from .policy import POLICIES, PolicyConfig, decide, matches_order
from .reader import Reader, describe_reader, get_reader, reading_window
from .state import State
from .world import (HttpWorld, RetryingWorld, ServiceUnavailable, WorldNotAllowed,  # noqa: F401
                    WorldRefused, WorldShapeError, count_returns, shape_issues, to_order,
                    to_ticket)

log = logging.getLogger("halden")
SAMPLES_DIR = Path(__file__).resolve().parents[2] / "docs" / "world-samples" / "halden-2.0.0"


def _parse_day(virtual_now) -> date:
    if not virtual_now:
        raise BadRequest("missing virtual_now")
    try:
        return date.fromisoformat(str(virtual_now)[:10])
    except ValueError as e:
        raise BadRequest(f"bad virtual_now {virtual_now!r}") from e


class Desk(BaseDesk):
    """Halden Trail's desk: ticket.created -> facts -> order -> history -> decide;
    the execution, approvals and backup poll are the kit's (BaseDesk)."""
    key_prefix = "halden"
    money_kinds = MONEY_KINDS
    line_keyed_kinds = LINE_KEYED_KINDS

    def __init__(self, world, state: State, policy: PolicyConfig, reader: Reader, version: str,
                 samples_dir: str | Path | None = None):
        samples = samples_dir if samples_dir is not None else os.environ.get(
            "HALDEN_SAMPLES_DIR", str(SAMPLES_DIR))
        super().__init__(world, state, version, samples)
        self.policy, self.reader = policy, reader

    # ------------------------------------------------------------ kit hooks
    @property
    def approval_channel(self) -> str:
        return self.policy.approval_channel

    def make_action(self, kind: str, **kw):
        return Action(kind, **kw)

    def call(self, action, subject, order_id, key):
        return actions.call(self.world, action, subject, order_id, key)

    def accepts_unclear(self, action, result: dict) -> bool:
        return action.kind == "replacement" and result.get("out_of_stock") is True

    def signal(self, action, result: dict):
        if action.kind == "replacement" and result.get("out_of_stock"):
            return ("out_of_stock", action.line_id)
        return None

    def rejected_rules(self) -> list[str]:
        return ["R10"]

    def approved_summary(self, aid: str, held: list) -> str:
        money = [a for a in held if a.kind in MONEY_KINDS]
        rules = sorted({r for a in held for r in a.rules}, key=lambda r: int(r[1:]))
        status = next((a.params["status"] for a in held if a.kind == "set_status"), "")
        return (f"approval {aid} approved: "
                + ", ".join(f"{a.kind} {fmt_cents(a.amount_cents)}" for a in money)
                + f" ({', '.join(rules)}); {status}")

    # Names kept from before the kit, used by tests and older code.
    def _execute(self, ticket_id, msg_key, order_id, actions_, stage):
        return self.execute(ticket_id, msg_key, order_id, actions_, stage)

    @staticmethod
    def _key(ticket_id: str, msg_key: str, action: Action, stage: str, seen: Counter) -> str:
        if action.kind in LINE_KEYED_KINDS:
            return f"halden:{ticket_id}:{action.line_id or '-'}:{action.kind}"
        n = seen[action.kind]
        seen[action.kind] += 1
        return f"halden:{ticket_id}:{msg_key}:{stage}:{action.kind}:{n}"

    def _fallback_to_person(self, ticket_id, msg_key, order_id, why: str, stage: str) -> dict:
        return self.fallback_to_person(ticket_id, msg_key, order_id, why, stage)

    # ------------------------------------------------------------ entry
    def handle(self, body: dict) -> dict:
        kind = body.get("kind")
        payload = body.get("payload") or {}
        if not isinstance(payload, dict):
            raise BadRequest("payload must be an object")
        if kind == "ticket.created":
            try:
                return self.ticket_created(payload, body.get("virtual_now"))
            except BadRequest:
                raise
            except DATA_ERRORS as e:
                # Missing or unparseable world data: a person takes the ticket. Other
                # failures (a world call that broke part-way) stay retryable (503):
                # the retry resumes and finished calls are not sent again.
                return self._cannot_handle(payload, e)
        if kind == "approval.decided":
            event_id = payload.get("event_id") or body.get("webhook_id")
            return self.approval_decided({**payload, "event_id": event_id})
        if kind == "refund.settled":
            return self.refund_settled(payload, body.get("webhook_id"), body.get("virtual_now"))
        raise BadRequest(f"unsupported kind {kind!r}")

    def _cannot_handle(self, payload: dict, error: Exception) -> dict:
        return self.cannot_handle(str(payload.get("ticket_id") or ""), error)

    # ------------------------------------------------------------ tickets
    def ticket_created(self, payload: dict, virtual_now) -> dict:
        read_by = time.monotonic() + reading_window()   # world calls keep the rest
        inline = payload.get("ticket") if isinstance(payload.get("ticket"), dict) else None
        ticket_id = str(payload.get("ticket_id") or (inline or {}).get("ticket_id")
                        or (inline or {}).get("id") or "")
        if not ticket_id:
            raise BadRequest("payload has no ticket_id")
        today = _parse_day(virtual_now)
        has_text = inline and any(k in inline for k in ("messages", "text", "body"))
        raw = inline if has_text else self.world.helpdesk_get_ticket(ticket_id)
        ticket = to_ticket(raw, ticket_id)
        msg_key = ticket.latest_message_id or hashlib.sha256(
            "\n".join(ticket.messages).encode()).hexdigest()[:16]

        with self._lock(f"ticket:{ticket_id}"):
            row = self.state.get_decision(ticket_id, msg_key)
            if row and row["state"] in ("complete", "deferred"):
                return row["result"]  # same message again: same answer, nothing re-run
            if row:  # an earlier attempt stopped part-way: resume it
                return self._run(ticket_id, msg_key, row["inputs"],
                                 Decision.from_dict(row["decision"]))

            policy = self._policy_for_ticket(ticket_id, virtual_now)
            facts = self.reader.read(ticket, deadline=read_by)
            order = self._resolve_order(ticket, facts, payload.get("order_id"))
            history = CustomerHistory()
            if order:
                # credit_line and customer_returns take the customer id.
                order.customer_id = order.customer_id or ticket.customer_id
                if order.gift:   # R8: store credit to the recipient who wrote in
                    order.gift_recipient_id = ticket.customer_id
                self._report_shape(ticket_id, msg_key, order)
                customer = order.customer_id or order.customer_email
                # R11: returns over the last 90 days (counted by warehouse arrival).
                raw_returns = self.world.helpdesk_customer_returns(customer, policy.recent_days)
                recent = count_returns(raw_returns, today, policy.recent_days)
                if recent is None:   # never read as 0: a person checks R11
                    log.warning("WORLD SHAPE MISMATCH ticket %s: helpdesk_customer_returns "
                                "answer not readable; keys: %s", ticket_id,
                                sorted(raw_returns) if isinstance(raw_returns, dict)
                                else type(raw_returns).__name__)
                    self._save_sample("customer_returns.json", raw_returns)
                history = CustomerHistory(recent)
            decision = decide(facts, order, history, today, policy)
            inputs = {"facts": facts.to_dict(), "order": order.to_dict() if order else None,
                      "history": history.recent_returns, "virtual_now": today.isoformat(),
                      "virtual_time": str(virtual_now), "policy_version": policy.version}
            if not self.state.start_decision(ticket_id, msg_key, policy.version,
                                             self.version, inputs, decision.to_dict()):
                row = self.state.get_decision(ticket_id, msg_key)  # another version won
                if row["state"] != "in_progress":
                    return row["result"]
                inputs, decision = row["inputs"], Decision.from_dict(row["decision"])
            return self._run(ticket_id, msg_key, inputs, decision)

    def _policy_for_ticket(self, ticket_id: str, virtual_now) -> PolicyConfig:
        """The policy in force when the ticket was first seen (virtual time), as
        recorded in the shared state by the factory; this process's own policy
        when no change has been recorded. A change therefore applies to tickets
        opened after it arrived on every version, old or new."""
        try:
            opened_at = self.state.ticket_opened(ticket_id, str(virtual_now))
        except ValueError as e:
            raise BadRequest(f"bad virtual_now {virtual_now!r}") from e
        name = self.state.policy_for(opened_at)
        if name is None:
            return self.policy
        if name not in POLICIES:
            log.warning("policy %s recorded but unknown to version %s; using %s",
                        name, self.version, self.policy.version)
            return self.policy
        return POLICIES[name]

    def _resolve_order(self, ticket, facts: Facts, payload_order_id=None) -> Order | None:
        """R9: the order the world names (ticket.created's order_id, then the help
        desk's own order on the ticket), else an order number from the text, else
        the customer (id or email) when it matches exactly one order."""
        world_refs = [str(r) for r in (payload_order_id, ticket.order_ref) if r]
        for number in list(dict.fromkeys(world_refs + facts.order_numbers)):
            raw = self.world.payments_get_order(number)
            if raw:
                return to_order(raw)
        customers = [c for c in dict.fromkeys([ticket.customer_id, ticket.customer_email]
                                              + facts.emails) if c]
        found: dict[str, Order] = {}
        for customer in customers:
            for raw in self.world.payments_find_orders(customer):
                order = to_order(raw)
                found[order.order_id] = order
        if len(found) == 1:
            return next(iter(found.values()))
        named = [o for o in found.values() if matches_order(facts, o)]
        return named[0] if len(named) == 1 else None  # several or none: ask (R9)

    def _report_shape(self, ticket_id: str, msg_key: str, order: Order) -> None:
        """Never skip silently: log WORLD SHAPE MISMATCH (field names only, no values)
        and leave an internal note on the ticket for a person (own idempotency key)."""
        issues = shape_issues(order)
        if not issues:
            return
        fields = ", ".join(order.world_fields) or "none"
        for issue in issues:
            log.warning("WORLD SHAPE MISMATCH ticket %s order %s: %s; order fields: %s",
                        ticket_id, order.order_id, issue, fields)
        text = (f"Automatic check on order {order.order_id}: "
                + "; ".join(issues) + ". Please check before relying on the automatic outcome. "
                f"Order fields the world sent: {fields}.")
        try:
            self._execute(ticket_id, msg_key, order.order_id,
                          [Action("note", params={"text": text})], "shape")
        except (ServiceUnavailable, WorldNotAllowed) as e:   # a note never blocks the ticket
            log.warning("shape note for ticket %s not added: %s", ticket_id, type(e).__name__)

    def _redecide(self, inputs: dict) -> Decision:
        return decide(Facts.from_dict(inputs["facts"]),
                      Order.from_dict(inputs["order"]) if inputs["order"] else None,
                      CustomerHistory(inputs["history"]),
                      date.fromisoformat(inputs["virtual_now"]),
                      POLICIES[inputs["policy_version"]])

    def _run(self, ticket_id: str, msg_key: str, inputs: dict, decision: Decision) -> dict:
        order_id = inputs["order"]["order_id"] if inputs["order"] else None
        while True:
            signal, results = self._execute(ticket_id, msg_key, order_id, decision.actions,
                                            "ticket")
            if signal and signal[0] == "out_of_stock":
                # R3: replacement out of stock -> decide again; the policy refunds instead.
                facts = inputs["facts"]
                facts["replacement_unavailable"] = facts["replacement_unavailable"] + [signal[1]]
                decision = self._redecide(inputs)
                self.state.update_decision(ticket_id, msg_key, inputs, decision.to_dict())
                continue
            if signal and signal[0] == "refused":
                result = self._fallback_to_person(ticket_id, msg_key, order_id, signal[1],
                                                  "refused")
                self.state.finish_decision(ticket_id, msg_key, "complete", result)
                return result
            break

        if decision.held:
            return self.hold(ticket_id, msg_key, decision, results, inputs.get("virtual_time"))
        result = {"status": "handled", "summary": decision.summary}
        self.state.finish_decision(ticket_id, msg_key, "complete", result)
        return result


# ---------------------------------------------------------------- HTTP
def create_app(world=None, state: State | None = None, policy_version: str | None = None,
               reader: Reader | None = None, version: str | None = None) -> Starlette:
    version = version or os.environ.get("HALDEN_VERSION", "1.0.0")
    policy = POLICIES[policy_version or os.environ.get("HALDEN_POLICY_VERSION", "v1")]
    state = state or State()
    if world is None:
        world = RetryingWorld(HttpWorld(os.environ.get("HALDEN_WORLD_MCP_URL", ""),
                                        os.environ.get("HALDEN_WORLD_TOKEN", "")))
    desk = Desk(world, state, policy, reader or get_reader(state=state), version)
    reader_name = describe_reader(desk.reader)
    log.info("halden %s (policy %s) starting; reader: %s", version, policy.version, reader_name)
    return create_service(desk, version, {"policy": policy.version, "reader": reader_name})
