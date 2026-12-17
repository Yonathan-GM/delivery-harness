"""The desk machinery every product shares (moved out of apps/halden/service.py).

BaseDesk gives a product:
- execute(): runs a decision's actions in order through the product's call(),
  each with a deterministic idempotency key, skipping calls already recorded
  as done in the shared state (so retries, re-sent requests and a newer version
  never act twice). A refusal stops the run ("refused" signal). A money call
  counts as done only on a clear success; an unclear answer or an answer that
  carries an error raises UnclearAnswer (the delivery answers 503, and the
  retry sends the same key).
- hold(): saves the held actions of a decision that needs approval, answers
  "deferred", and applies a decision that arrived before its approval.
- approval_decided(): approved -> run the held actions; rejected -> note and
  hand to a person. Deduplicated on approval_id (and webhook ids upstream).
- check_stale_approvals(): backup poll of teamchat_get_approval for approvals
  still pending APPROVAL_POLL_MINUTES virtual minutes after they were asked.
- refund_settled(), cannot_handle(), fallback_to_person().

A product supplies: call(action, subject, order_id, key) -> (tool, result), and
may override key(), line_keyed(), signal(), make_action(), approved_summary().
"""
from __future__ import annotations

import json
import logging
import threading
from collections import Counter, defaultdict
from dataclasses import asdict
from pathlib import Path

from .models import Action, fmt_cents
from .world import ServiceUnavailable, WorldNotAllowed, WorldRefused, WorldShapeError, clear_success

log = logging.getLogger("kit.desk")

# What a missing field, a wrong type or a value that does not parse raises.
DATA_ERRORS = (WorldShapeError, KeyError, TypeError, ValueError, AttributeError, IndexError)
APPROVAL_POLL_MINUTES = 25   # decisions come ~20 virtual minutes after the request
APPROVED_WORDS = {"approved", "approve", "accepted", "granted", "yes"}
REJECTED_WORDS = {"rejected", "reject", "denied", "declined", "no"}
MONEY_KINDS = ("refund", "credit")


class UnclearAnswer(RuntimeError):
    """A money call's answer is not a clear success: nothing is recorded and the
    delivery answers 503, so the retry repeats the call with the same key."""


class BadRequest(ValueError):
    """The delivery itself is malformed: answered 'rejected' (a final answer)."""


def outcome_of(payload: dict) -> str | None:
    """approved | rejected from an approval answer or event, else None."""
    if not isinstance(payload, dict):
        return None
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


class BaseDesk:
    key_prefix = "kit"
    money_kinds: tuple = MONEY_KINDS
    line_keyed_kinds: tuple = MONEY_KINDS

    def __init__(self, world, state, version: str, samples_dir: str | Path | None = None):
        self.world, self.state, self.version = world, state, version
        self.samples_dir = samples_dir
        self._locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._guard = threading.Lock()
        self._polling = threading.Lock()   # one approval backup check at a time

    # ------------------------------------------------------------ product hooks
    approval_channel = "approvals"

    def call(self, action, subject: str, order_id: str | None, key: str):
        raise NotImplementedError

    def make_action(self, kind: str, **kw):
        return Action(kind, **kw)

    def line_keyed(self, action) -> bool:
        return action.kind in self.line_keyed_kinds

    def signal(self, action, result: dict):
        """A product signal that stops the run after this action (e.g. out of stock)."""
        return None

    def accepts_unclear(self, action, result: dict) -> bool:
        """A line-keyed answer that is not a clear success but still final."""
        return False

    def key(self, subject: str, msg_key: str, action, stage: str, seen: Counter) -> str:
        """Money and line actions: product + subject + line + action (one per line per
        subject, whatever message caused it). Others also carry the message and stage."""
        if self.line_keyed(action):
            return f"{self.key_prefix}:{subject}:{action.line_id or '-'}:{action.kind}"
        n = seen[action.kind]
        seen[action.kind] += 1
        return f"{self.key_prefix}:{subject}:{msg_key}:{stage}:{action.kind}:{n}"

    def approved_summary(self, aid: str, held: list) -> str:
        money = [a for a in held if a.kind in self.money_kinds]
        rules = sorted({r for a in held for r in a.rules})
        status = next((a.params.get("status", "") for a in held if a.kind == "set_status"), "")
        return (f"approval {aid} approved: "
                + ", ".join(f"{a.kind} {fmt_cents(a.amount_cents)}" for a in money)
                + (f" ({', '.join(rules)})" if rules else "") + (f"; {status}" if status else ""))

    def rejected_rules(self) -> list[str]:
        return []

    def load_action(self, d: dict):
        return self.make_action(**d)

    # ------------------------------------------------------------ helpers
    def _lock(self, key: str) -> threading.Lock:
        with self._guard:
            return self._locks[key]

    def _save_sample(self, name: str, data) -> None:
        """Keep a raw world answer we could not read, to learn its shape."""
        if not self.samples_dir:
            return
        try:
            path = Path(self.samples_dir) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, indent=2, default=str) + "\n")
        except OSError as e:
            log.warning("sample %s not saved: %s", name, type(e).__name__)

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

    def cannot_handle(self, subject: str, error: Exception) -> dict:
        """Data that is missing or does not parse never crashes the delivery: an
        internal note says why, a person takes it, and the answer is "handled"
        ("rejected" only if even that could not be done)."""
        why = f"{type(error).__name__}: {str(error)[:300]}"
        if isinstance(error, WorldShapeError):
            log.warning("WORLD SHAPE MISMATCH %s: %s", subject, why)
        else:
            log.exception("%s could not be handled automatically", subject)
        if not subject:
            return {"status": "rejected", "summary": f"no ticket id; nothing done ({why})"}
        note = (f"Automatic handling stopped: the ticket or order data could not be read "
                f"({why}). Nothing was refunded or credited by the desk for this message. "
                "Handed to a person; please handle it by hand.")
        try:
            signal, _ = self.execute(subject, "unreadable", None,
                                     [self.make_action("note", params={"text": note}),
                                      self.make_action("hand_to_person",
                                                       params={"reason": "unreadable data"})],
                                     "unreadable")
            failed = signal[1] if signal else None
        except Exception as e2:
            failed = type(e2).__name__
        if failed:
            log.warning("%s: could not hand to a person either: %s", subject, str(failed)[:200])
            return {"status": "rejected",
                    "summary": f"data could not be read ({type(error).__name__}) and the "
                               f"ticket could not be handed to a person; nothing done"}
        return {"status": "handled",
                "summary": f"handed to a person: data could not be read "
                           f"({type(error).__name__}); with_person"}

    def fallback_to_person(self, subject, msg_key, order_id, why: str, stage: str) -> dict:
        note = f"Automatic handling stopped: {why}. Handed to a person; check before acting."
        self.execute(subject, msg_key, order_id,
                     [self.make_action("note", params={"text": note}),
                      self.make_action("hand_to_person", params={"reason": why})], stage)
        return {"status": "handled", "summary": f"handed to a person: {why}; with_person"}

    # ------------------------------------------------------------ approvals
    def hold(self, subject: str, msg_key: str, decision, results: dict, requested_at) -> dict:
        """The decision's held actions wait for approval: saved, "deferred"."""
        res = results.get("request_approval") or {}
        approval_id = str(res.get("approval_id") or res.get("id") or f"{subject}:{msg_key}")
        self.state.save_approval(approval_id, subject, msg_key,
                                 [asdict(a) for a in decision.held], requested_at=requested_at)
        result = {"status": "deferred", "summary": f"{decision.summary} [approval {approval_id}]"}
        self.state.finish_decision(subject, msg_key, "deferred", result)
        early = self.state.pop_early_decision(approval_id)
        if early:  # the decision overtook the request: apply it now
            return self.approval_decided({"approval_id": approval_id,
                                          "decision": early["outcome"],
                                          "event_id": early["event_id"]})
        return result

    def approval_decided(self, payload: dict) -> dict:
        nested = payload.get("approval") if isinstance(payload.get("approval"), dict) else {}
        approval_id = str(payload.get("approval_id") or nested.get("approval_id")
                          or nested.get("id") or "")
        event_id = payload.get("event_id")
        outcome = outcome_of(payload) or outcome_of(nested)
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
            subject, msg_key = row["ticket_id"], row["msg_key"]
            dec = self.state.get_decision(subject, msg_key)
            order = (dec["inputs"].get("order") if dec else None) or {}
            order_id = order.get("order_id") if isinstance(order, dict) else None

            if outcome == "approved":
                held = [self.load_action(a) for a in row["held"]]
                signal, _ = self.execute(subject, msg_key, order_id, held, "approved")
                if signal:
                    result = self.fallback_to_person(subject, msg_key, order_id,
                                                     f"{signal[0]} {signal[1]}", "approved-stop")
                else:
                    result = {"status": "handled", "summary": self.approved_summary(aid, held)}
                self.state.finish_approval(aid, "done")
            else:
                rules = self.rejected_rules()
                note = (f"Approval {aid} was rejected in {self.approval_channel}. "
                        "No refund or credit made. Handed to a person to reply.")
                self.execute(subject, msg_key, order_id,
                             [self.make_action("note", rules=rules, params={"text": note}),
                              self.make_action("hand_to_person", rules=rules,
                                               params={"reason": "approval rejected"})],
                             "rejected")
                result = {"status": "handled",
                          "summary": f"approval {aid} rejected: no money moved; with_person"}
                self.state.finish_approval(aid, "rejected")
            self.state.finish_decision(subject, msg_key, "complete", result)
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
                    got = self.get_approval(aid)
                except Exception as e:  # unknown id, outage: try again after the next delivery
                    log.warning("teamchat_get_approval %s failed: %s", aid, type(e).__name__)
                    continue
                got = got if isinstance(got, dict) else {}
                nested = got.get("approval") if isinstance(got.get("approval"), dict) else {}
                outcome = outcome_of(got) or outcome_of(nested)
                if outcome:
                    results.append(self.approval_decided(
                        {"approval_id": aid, "decision": outcome, "event_id": f"poll:{aid}"}))
        except ValueError as e:
            log.warning("approval backup check skipped: %s", e)
        finally:
            self._polling.release()
        return results

    def get_approval(self, approval_id: str):
        return self.world.teamchat_get_approval(approval_id)

    # ------------------------------------------------------------ execution
    def execute(self, subject: str, msg_key: str, order_id: str | None, actions: list,
                stage: str):
        """Run actions in order, skipping finished ones. Returns (signal, results):
        signal is None, a product signal (e.g. ("out_of_stock", line_id)) or
        ("refused", reason)."""
        seen: Counter = Counter()
        results: dict[str, dict] = {}
        for action in actions:
            key = self.key(subject, msg_key, action, stage, seen)
            res = self.state.done_result(key)
            if res is None:
                try:
                    tool, res = self.call(action, subject, order_id, key)
                except WorldRefused as e:
                    log.warning("world refused %s for %s: %s", action.kind, subject, e)
                    return ("refused", f"{action.kind} refused: {e}"), results
                res = res if isinstance(res, dict) else {"value": res}
                if res.get("error"):   # any answer carrying an error is a failure
                    log.warning("error answer to %s for %s; not recorded, will retry",
                                action.kind, subject)
                    raise UnclearAnswer(f"{action.kind}: the world answered an error")
                if self.line_keyed(action) and not (clear_success(res)
                                                    or self.accepts_unclear(action, res)):
                    # Not recorded as done: the retry sends the same call with the
                    # same idempotency key, so the world acts at most once.
                    log.warning("unclear answer to %s for %s (keys: %s); not recorded, "
                                "will retry", action.kind, subject, sorted(res))
                    raise UnclearAnswer(f"{action.kind}: no clear success from the world")
                self.state.record_done(key, tool, res, self.version)
            results[action.kind] = res
            sig = self.signal(action, res)
            if sig:
                return sig, results
        return None, results


__all__ = ["BaseDesk", "BadRequest", "UnclearAnswer", "DATA_ERRORS", "outcome_of",
           "APPROVAL_POLL_MINUTES", "ServiceUnavailable", "WorldNotAllowed"]
