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

Exactly once: every world call that changes something carries a deterministic
idempotency key, and finished calls are recorded in the shared state so a
retry or a newer version skips them. Money keys are ticket + line + action;
communication keys also carry the customer message they answer.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
import logging
import os
import threading
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import date
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .models import (LINE_KEYED_KINDS, MONEY_KINDS, Action, CustomerHistory, Decision, Facts,
                     Order, fmt_cents)
from .policy import POLICIES, PolicyConfig, decide, matches_order
from .reader import Reader, describe_reader, get_reader, reading_window
from .state import State
from .world import (HttpWorld, RetryingWorld, ServiceUnavailable, WorldNotAllowed,
                    WorldRefused, WorldShapeError, clear_success, count_returns,
                    shape_issues, to_order, to_ticket)

log = logging.getLogger("halden")
SAMPLES_DIR = Path(__file__).resolve().parents[2] / "docs" / "world-samples" / "halden-2.0.0"
# What a missing field, a wrong type or a value that does not parse raises.
DATA_ERRORS = (WorldShapeError, KeyError, TypeError, ValueError, AttributeError, IndexError)

APPROVAL_POLL_MINUTES = 25   # decisions come ~20 virtual minutes after the request
APPROVED_WORDS = {"approved", "approve", "accepted", "granted", "yes"}
REJECTED_WORDS = {"rejected", "reject", "denied", "declined", "no"}


class UnclearAnswer(RuntimeError):
    """A money call's answer is not a clear success: nothing is recorded and the
    delivery answers 503, so the retry repeats the call with the same key."""


class BadRequest(ValueError):
    """The delivery itself is malformed: answered 'rejected' (a final answer)."""


def _parse_day(virtual_now) -> date:
    if not virtual_now:
        raise BadRequest("missing virtual_now")
    try:
        return date.fromisoformat(str(virtual_now)[:10])
    except ValueError as e:
        raise BadRequest(f"bad virtual_now {virtual_now!r}") from e


def _outcome(payload: dict) -> str | None:
    for k in ("decision", "outcome", "status", "result"):
        v = payload.get(k)
        if isinstance(v, str):
            if v.lower() in APPROVED_WORDS:
                return "approved"
            if v.lower() in REJECTED_WORDS:
                return "rejected"
    if isinstance(payload.get("approved"), bool):
        return "approved" if payload["approved"] else "rejected"
    return None


class Desk:
    def __init__(self, world, state: State, policy: PolicyConfig, reader: Reader, version: str,
                 samples_dir: str | Path | None = None):
        self.world, self.state, self.policy = world, state, policy
        # Raw world answers we could not read are kept here (docs/world-samples/...).
        self.samples_dir = samples_dir if samples_dir is not None else os.environ.get(
            "HALDEN_SAMPLES_DIR", str(SAMPLES_DIR))
        self.reader, self.version = reader, version
        self._locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._guard = threading.Lock()
        self._polling = threading.Lock()   # one approval backup check at a time

    def _lock(self, key: str) -> threading.Lock:
        with self._guard:
            return self._locks[key]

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

    def refund_settled(self, data: dict, event_id, timestamp) -> dict:
        refund_id = str(data.get("refund_id") or "")
        if not refund_id:
            raise BadRequest("refund.settled without refund_id")
        amount = data.get("amount")
        new = self.state.record_settlement(
            refund_id, data.get("order_id"), amount if isinstance(amount, int) else None,
            str(data.get("status") or "settled"), event_id, timestamp)
        return {"status": "handled", "summary": f"refund {refund_id} settled"
                + ("" if new else " (already recorded)")}

    def _save_sample(self, name: str, data) -> None:
        """Keep a raw world answer we could not read, to learn its shape (no tokens:
        world answers carry none)."""
        if not self.samples_dir:
            return
        try:
            path = Path(self.samples_dir) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, indent=2, default=str) + "\n")
        except OSError as e:
            log.warning("sample %s not saved: %s", name, type(e).__name__)

    def _cannot_handle(self, payload: dict, error: Exception) -> dict:
        """A ticket whose world data is missing or does not parse never crashes the
        delivery: an internal note says why, a person takes the ticket, and the
        answer is "handled" ("rejected" only if even that could not be done)."""
        ticket_id = str(payload.get("ticket_id") or "")
        why = f"{type(error).__name__}: {str(error)[:300]}"
        if isinstance(error, WorldShapeError):
            log.warning("WORLD SHAPE MISMATCH ticket %s: %s", ticket_id, why)
        else:
            log.exception("ticket %s could not be handled automatically", ticket_id)
        if not ticket_id:
            return {"status": "rejected", "summary": f"no ticket id; nothing done ({why})"}
        note = (f"Automatic handling stopped: the ticket or order data could not be read "
                f"({why}). Nothing was refunded or credited by the desk for this message. "
                "Handed to a person; please handle it by hand.")
        try:
            signal, _ = self._execute(ticket_id, "unreadable", None,
                                      [Action("note", params={"text": note}),
                                       Action("hand_to_person",
                                              params={"reason": "unreadable data"})],
                                      "unreadable")
            failed = signal[1] if signal else None
        except Exception as e2:
            failed = type(e2).__name__
        if failed:
            log.warning("ticket %s: could not hand to a person either: %s", ticket_id,
                        str(failed)[:200])
            return {"status": "rejected",
                    "summary": f"data could not be read ({type(error).__name__}) and the "
                               f"ticket could not be handed to a person; nothing done"}
        return {"status": "handled",
                "summary": f"handed to a person: data could not be read "
                           f"({type(error).__name__}); with_person"}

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
            res = results.get("request_approval") or {}
            approval_id = str(res.get("approval_id") or res.get("id")
                              or f"{ticket_id}:{msg_key}")
            self.state.save_approval(approval_id, ticket_id, msg_key,
                                     [asdict(a) for a in decision.held],
                                     requested_at=inputs.get("virtual_time"))
            result = {"status": "deferred",
                      "summary": f"{decision.summary} [approval {approval_id}]"}
            self.state.finish_decision(ticket_id, msg_key, "deferred", result)
            early = self.state.pop_early_decision(approval_id)
            if early:  # the decision overtook the request: apply it now
                return self.approval_decided({"approval_id": approval_id,
                                              "decision": early["outcome"],
                                              "event_id": early["event_id"]})
            return result
        result = {"status": "handled", "summary": decision.summary}
        self.state.finish_decision(ticket_id, msg_key, "complete", result)
        return result

    def _fallback_to_person(self, ticket_id, msg_key, order_id, why: str, stage: str) -> dict:
        note = f"Automatic handling stopped: {why}. Handed to a person; check before acting."
        self._execute(ticket_id, msg_key, order_id,
                      [Action("note", params={"text": note}),
                       Action("hand_to_person", params={"reason": why})], stage)
        return {"status": "handled", "summary": f"handed to a person: {why}; with_person"}

    # ------------------------------------------------------------ approvals
    def approval_decided(self, payload: dict) -> dict:
        nested = payload.get("approval") if isinstance(payload.get("approval"), dict) else {}
        approval_id = str(payload.get("approval_id") or nested.get("approval_id")
                          or nested.get("id") or "")
        event_id = payload.get("event_id")
        outcome = _outcome(payload) or _outcome(nested)
        if outcome is None:
            raise BadRequest("approval.decided without a decision")
        row = self.state.get_approval(approval_id) if approval_id else None
        if not row and payload.get("ticket_id"):
            row = self.state.find_open_approval_for_ticket(str(payload["ticket_id"]))
        if not row:
            if approval_id:  # reordered: keep the decision until the approval is saved
                self.state.save_early_decision(approval_id, outcome, event_id)
                return {"status": "handled", "summary":
                        f"approval {approval_id} not seen yet; {outcome} kept for when it is"}
            return {"status": "handled", "summary": "approval.decided without approval_id; "
                                                    "nothing changed"}
        aid = row["approval_id"]

        with self._lock(f"approval:{aid}"):
            if not self.state.claim_approval(aid, outcome, event_id):
                self.state.note_event(aid, event_id)
                return {"status": "handled",
                        "summary": f"approval {aid} already decided; nothing changed"}
            row = self.state.get_approval(aid)
            ticket_id, msg_key = row["ticket_id"], row["msg_key"]
            dec = self.state.get_decision(ticket_id, msg_key)
            order_id = dec["inputs"]["order"]["order_id"] if dec and dec["inputs"]["order"] else None

            if outcome == "approved":
                held = [Action(**a) for a in row["held"]]
                signal, _ = self._execute(ticket_id, msg_key, order_id, held, "approved")
                if signal:
                    result = self._fallback_to_person(ticket_id, msg_key, order_id,
                                                      f"{signal[0]} {signal[1]}", "approved-stop")
                else:
                    money = [a for a in held if a.kind in MONEY_KINDS]
                    rules = sorted({r for a in held for r in a.rules}, key=lambda r: int(r[1:]))
                    status = next((a.params["status"] for a in held if a.kind == "set_status"), "")
                    result = {"status": "handled", "summary":
                              f"approval {aid} approved: "
                              + ", ".join(f"{a.kind} {fmt_cents(a.amount_cents)}" for a in money)
                              + f" ({', '.join(rules)}); {status}"}
                self.state.finish_approval(aid, "done")
            else:
                note = (f"Approval {aid} was rejected in {self.policy.approval_channel}. "
                        "No refund or credit made. Handed to a person to reply.")
                self._execute(ticket_id, msg_key, order_id,
                              [Action("note", rules=["R10"], params={"text": note}),
                               Action("hand_to_person", rules=["R10"],
                                      params={"reason": "approval rejected"})], "rejected")
                result = {"status": "handled",
                          "summary": f"approval {aid} rejected: no money moved; with_person"}
                self.state.finish_approval(aid, "rejected")
            self.state.finish_decision(ticket_id, msg_key, "complete", result)
            return result

    def check_stale_approvals(self, virtual_now) -> list[dict]:
        """Backup for a lost approval.decided: ask team chat about every approval
        still pending APPROVAL_POLL_MINUTES virtual minutes after it was requested."""
        if not virtual_now or not self._polling.acquire(blocking=False):
            return []
        results = []
        try:
            for aid in self.state.stale_approvals(str(virtual_now), APPROVAL_POLL_MINUTES):
                try:
                    got = self.world.teamchat_get_approval(aid)
                except Exception as e:  # unknown id, outage: try again after the next delivery
                    log.warning("teamchat_get_approval %s failed: %s", aid, type(e).__name__)
                    continue
                got = got if isinstance(got, dict) else {}
                nested = got.get("approval") if isinstance(got.get("approval"), dict) else {}
                outcome = _outcome(got) or _outcome(nested)
                if outcome:
                    results.append(self.approval_decided(
                        {"approval_id": aid, "decision": outcome, "event_id": f"poll:{aid}"}))
        except ValueError as e:
            log.warning("approval backup check skipped: %s", e)
        finally:
            self._polling.release()
        return results

    # ------------------------------------------------------------ execution
    @staticmethod
    def _key(ticket_id: str, msg_key: str, action: Action, stage: str, seen: Counter) -> str:
        if action.kind in LINE_KEYED_KINDS:
            return f"halden:{ticket_id}:{action.line_id or '-'}:{action.kind}"
        n = seen[action.kind]
        seen[action.kind] += 1
        return f"halden:{ticket_id}:{msg_key}:{stage}:{action.kind}:{n}"

    def _execute(self, ticket_id: str, msg_key: str, order_id: str | None,
                 actions: list[Action], stage: str):
        """Run actions in order, skipping finished ones. Returns (signal, results):
        signal is None, ("out_of_stock", line_id) or ("refused", reason)."""
        seen: Counter = Counter()
        results: dict[str, dict] = {}
        for action in actions:
            key = self._key(ticket_id, msg_key, action, stage, seen)
            res = self.state.done_result(key)
            if res is None:
                try:
                    tool, res = self._call(action, ticket_id, order_id, key)
                except WorldRefused as e:
                    log.warning("world refused %s for %s: %s", action.kind, ticket_id, e)
                    return ("refused", f"{action.kind} refused: {e}"), results
                res = res if isinstance(res, dict) else {"value": res}
                if res.get("error"):   # any answer carrying an error is a failure
                    log.warning("error answer to %s for %s; not recorded, will retry",
                                action.kind, ticket_id)
                    raise UnclearAnswer(f"{action.kind}: the world answered an error")
                if action.kind in LINE_KEYED_KINDS and not (
                        clear_success(res) or (action.kind == "replacement"
                                               and res.get("out_of_stock") is True)):
                    # Not recorded as done: the retry sends the same call with the
                    # same idempotency key, so the world acts at most once.
                    log.warning("unclear answer to %s for %s (keys: %s); not recorded, "
                                "will retry", action.kind, ticket_id, sorted(res))
                    raise UnclearAnswer(f"{action.kind}: no clear success from the world")
                self.state.record_done(key, tool, res, self.version)
            results[action.kind] = res
            if action.kind == "replacement" and res.get("out_of_stock"):
                return ("out_of_stock", action.line_id), results
        return None, results

    def _call(self, a: Action, ticket_id: str, order_id: str | None, key: str):
        w, p = self.world, a.params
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

    async def deliver(request: Request):
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return JSONResponse({"status": "rejected", "summary": "body must be a JSON object"})
        rid = body.get("request_id")
        try:
            result = await asyncio.to_thread(desk.handle, body)
        except BadRequest as e:
            result = {"status": "rejected", "summary": str(e)}
        except WorldNotAllowed:
            result = {"status": "rejected",
                      "summary": "world not called: its mcp_url is not https://"}
        except Exception as e:
            # Not a final answer: the front door does not store it, so the retry
            # comes back here and resumes (finished world calls are skipped).
            log.exception("delivery %s failed", rid)
            return JSONResponse({"request_id": rid, "status": "rejected",
                                 "summary": f"temporary error: {type(e).__name__}"},
                                status_code=503)
        log.info("delivery %s kind=%s -> %s: %s", rid, body.get("kind"), result["status"],
                 result["summary"])
        if body.get("virtual_now"):  # approval backup, off the delivery's path
            threading.Thread(target=desk.check_stale_approvals, args=(body["virtual_now"],),
                             daemon=True).start()
        return JSONResponse({"request_id": rid, **result, "version": version})

    async def health(_):
        return JSONResponse({"ok": True, "version": version, "policy": policy.version,
                             "reader": reader_name})

    app = Starlette(routes=[Route("/deliver", deliver, methods=["POST"]),
                            Route("/health", health)])
    app.state.desk = desk
    return app
