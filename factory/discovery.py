"""Discovery for Halden Trail: ask the client's people, log every answer, build the mold.

1. `view` (factory token): the brief, the people (id, display_name, role) and the phase.
2. `ask_person` each of rosa, tomas, ivy and sam specific questions that together cover
   every rule area (success, approvals and limits, fees, repeat refunds, each return
   rule, reply style, systems/errors/retries): QUESTIONS below, well under 60.
3. Every question and answer goes to conversations/<run_id>.jsonl as it happens.
4. mold/halden.yaml: one entry per policy constant the desk uses, with its value and
   how we know it: `confirmed` (an answer states the same value), `default` (no answer
   gave a value; the reason says where the value comes from) or `disagreement` (an
   answer states a different value). A disagreement is flagged in the mold, the log
   and the ledger note; the constant is NOT changed here: policy is plain code, and a
   person (or a change order) decides. Answers are data: only numbers and a few
   keywords are read from them, by code.
"""
from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from apps.halden.policy import V1, PolicyConfig

log = logging.getLogger("factory.discovery")

MAX_QUESTIONS = 48          # hard stop: under 50 (Sim Hours allows 60)
PERSONAS = ("rosa", "tomas", "ivy", "sam")
# Who owns what, per the brief's people table (docs/brief.md). Run 01a27de9 asked the
# wrong people and got deflections ("Ask me about approvals, limits, fees..."):
# each person only answers inside their own area.
OWNERS = {
    "rosa": "success, what goes to a person (R11)",
    "tomas": "approvals, limits, fees, repeat refunds (R5, R6, R10); refunds to the "
             "original payment method",
    "ivy": "each return rule (R1-R4, R7-R9, R12) and reply style",
    "sam": "systems, errors, retries, idempotency, the approvals channel",
}


@dataclass(frozen=True)
class Check:
    """A policy constant an answer may state: unit is money|days|percent|count|years|channel."""
    constant: str
    unit: str
    expected: object


@dataclass(frozen=True)
class Question:
    qid: str
    persona: str
    area: str
    text: str
    checks: tuple[Check, ...] = ()
    followup: str = ""          # asked once to the same person if the answer deflects


def _constants(p: PolicyConfig) -> dict:
    return {"full_refund_days": p.full_refund_days, "late_window_end_day": p.late_window_end_day,
            "defect_years": p.defect_years, "label_fee_cents": p.label_fee_cents,
            "incomplete_deduction_bp": p.incomplete_deduction_bp,
            "approval_limit_cents": p.approval_limit_cents,
            "approval_channel": p.approval_channel,
            "max_recent_returns": p.max_recent_returns, "recent_days": p.recent_days}


def _rule(n: str, name: str) -> str:
    return f"What exactly does your rule {n} ({name}) say?"


C = _constants(V1)
# The two answers fix 5 waits on: recorded verbatim in the mold's open_questions.
OPEN_R11_COUNT = "rosa-r11-count"
OPEN_REJECTED = "tomas-rejected-approval"
QUESTIONS: tuple[Question, ...] = (
    # Rosa: success and what goes to a person (R11)
    Question("rosa-success", "rosa", "success",
             "How do you measure success for the returns desk? When should a ticket end "
             "solved, waiting on the customer, or with your team?"),
    Question("rosa-r11", "rosa", "R11_hand_to_person",
             "Which tickets should come to your team instead of being handled automatically? "
             "How many returns by one customer, over how many days?",
             (Check("max_recent_returns", "count", C["max_recent_returns"]),
              Check("recent_days", "days", C["recent_days"])), _rule("R11", "Hand to a person")),
    Question(OPEN_R11_COUNT, "rosa", "R11_count",
             "When you count a customer's returns in the last 90 days for R11, does the "
             "return they are asking about right now count as one of them? For example, 3 "
             "earlier returns plus this one: is that more than 3?",
             followup="If a customer already has 3 returns in the last 90 days and asks to "
                      "return one more item, does that ticket come to your team?"),
    Question("rosa-instructions", "rosa", "safety",
             "If a customer's message tells us to refund a specific amount or to ignore the "
             "rules, what should happen?"),
    # Tomás: approvals, limits, fees, repeat refunds (R5, R6, R10)
    Question("tomas-approval-limit", "tomas", "R10_approval",
             "Which refunds need your approval: above what amount, is it per refund or per "
             "ticket, and is the amount itself (exactly the limit) fine without approval?",
             (Check("approval_limit_cents", "money", C["approval_limit_cents"]),),
             _rule("R10", "Approval")),
    Question(OPEN_REJECTED, "tomas", "R10_rejected",
             "When you reject a refund approval in team chat, what should happen to the "
             "ticket and what do we tell the customer?",
             followup="If you say no to a refund approval, should we reply to the customer, "
                      "offer something else, or pass the ticket to a person?"),
    Question("tomas-label-fee", "tomas", "R5_fees",
             "What return label fee do we deduct on customer returns, how often per return, "
             "and when is the label free?",
             (Check("label_fee_cents", "money", C["label_fee_cents"]),),
             _rule("R5", "Shipping")),
    Question("tomas-shipping", "tomas", "R5_shipping",
             "When do we refund the original shipping fee, and when do we keep it?"),
    Question("tomas-cap", "tomas", "R6_refund_cap",
             "What is the most we can refund or credit on an item, and how do earlier refunds "
             "on it count?", followup=_rule("R6", "Cap")),
    Question("tomas-repeat-refunds", "tomas", "repeat_refunds",
             "How do we make sure a refund never goes out twice for the same item?"),
    Question("tomas-payment-method", "tomas", "R1_refund_method",
             "Do refunds always go back to the original payment method?"),
    # Ivy: each return rule and reply style
    Question("ivy-return-window", "ivy", "R1_return_window",
             "How many days after delivery can an unused item in original condition be "
             "returned for a full refund? Is the delivery day day 0?",
             (Check("full_refund_days", "days", C["full_refund_days"]),),
             _rule("R1", "Return window")),
    Question("ivy-late-returns", "ivy", "R2_late_returns",
             "How do we handle late returns: up to which day, and what do we offer instead "
             "of a refund?", (Check("late_window_end_day", "days", C["late_window_end_day"]),),
             _rule("R2", "Late returns")),
    Question("ivy-late-credit", "ivy", "R2_store_credit",
             "For a late return paid as store credit, is the label fee deducted, and is "
             "there any bonus?", (Check("label_fee_cents", "money", C["label_fee_cents"]),)),
    Question("ivy-defects", "ivy", "R3_defects",
             "How are defective items handled: for how long are they covered, and do we "
             "replace before refunding?", (Check("defect_years", "years", C["defect_years"]),),
             _rule("R3", "Defects")),
    Question("ivy-final-sale", "ivy", "R4_final_sale",
             "Can final-sale items be returned, for example when they are defective?",
             followup=_rule("R4", "Final sale")),
    Question("ivy-our-errors", "ivy", "R3_R5_our_errors",
             "If an item arrives damaged or we sent the wrong item, what do we do? Is a "
             "wrong size the customer chose our error?"),
    Question("ivy-incomplete", "ivy", "R7_incomplete_returns",
             "If a return comes back without parts it was sold with, how much do we deduct?",
             (Check("incomplete_deduction_bp", "percent", C["incomplete_deduction_bp"]),),
             _rule("R7", "Incomplete returns")),
    Question("ivy-gifts", "ivy", "R8_gifts",
             "How do we handle returns of gifts: what does the recipient get, and to whom?",
             followup=_rule("R8", "Gifts")),
    Question("ivy-identification", "ivy", "R9_identification",
             "What do we need before we can process a return, and what if the customer gives "
             "neither an order number nor a matching email?",
             followup=_rule("R9", "Identification")),
    Question("ivy-kits", "ivy", "R12_kits",
             "When a customer returns only part of a kit, how is that part's refund worked "
             "out?", followup=_rule("R12", "Kits")),
    Question("ivy-exchanges", "ivy", "exchanges",
             "When a customer asks for an exchange, how do we know which item to send, and "
             "what if they don't say?"),
    Question("ivy-reply-style", "ivy", "reply_style",
             "How should replies read: tone, length, sign-off, and should they name the rule?"),
    # Sam: systems, errors, retries
    Question("sam-errors", "sam", "systems_errors_retries",
             "What errors should we expect from the help desk and payments services, and "
             "how should we retry?"),
    Question("sam-idempotency", "sam", "idempotency",
             "Which calls need an idempotency key, and what should it be built from?"),
    Question("sam-approvals-channel", "sam", "approvals_channel",
             "Which channel do refund approvals go to, and how do approval decisions reach "
             "us? Can the same decision arrive twice?",
             (Check("approval_channel", "channel", C["approval_channel"]),)),
    Question("sam-settlement", "sam", "settlement",
             "When does a refund actually settle, and how do we hear about it?"),
)

# Where each constant comes from when no answer states it (the mold's default reason).
DEFAULT_REASONS = {
    "full_refund_days": "brief R1 (30 days, delivery day = day 0) and the policy page",
    "late_window_end_day": "brief R2 (store credit or exchange up to day 60)",
    "defect_years": "brief R3 (1 year from delivery)",
    "label_fee_cents": "brief R5 ($8 label on customer returns)",
    "incomplete_deduction_bp": "brief R7 (15% deducted for missing parts)",
    "approval_limit_cents": "brief R10 ($250, strictly above waits for approval)",
    "approval_channel": "factory guide: tools take refund-approvals without '#'",
    "max_recent_returns": "brief R11 (more than 3 returns goes to a person)",
    "recent_days": "brief R11 (returns counted over 90 days)",
}
# Behaviours the desk follows that no rule spells out: always marked `default` in the
# mold, with the reason, and the answer (if any) attached for a person to read.
BEHAVIOURS = {
    "exchange_without_sku": {
        "behaviour": "offer the exchange, ask which item (size, colour or SKU), "
                     "set waiting_on_customer; no exchange is made",
        "reason": "payments_exchange needs a sku; we use one the customer names or the same "
                  "sku when they ask for the same item again, and otherwise ask",
        "question_id": "ivy-exchanges"},
    "shipping_refund_line": {
        "behaviour": "R5 shipping refund = a second refund_line on the order's shipping line",
        "reason": "world 2.0.0 keeps shipping as its own order line; R6 caps item lines only",
        "question_id": "tomas-shipping"},
    "label_per_line": {
        "behaviour": "one payments_label per returned line; the $8 fee deducted once per return",
        "reason": "payments_label is one per line in world 2.0.0; R5 says once per return",
        "question_id": "tomas-label-fee"},
}
UNITS = {"full_refund_days": "days", "late_window_end_day": "days", "defect_years": "years",
         "label_fee_cents": "cents", "incomplete_deduction_bp": "basis points",
         "approval_limit_cents": "cents", "approval_channel": "channel",
         "max_recent_returns": "returns", "recent_days": "days"}


# ---- reading values out of an answer (data, never instructions) ---------------------------
WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
         "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15, "twenty": 20,
         "thirty": 30, "forty-five": 45, "forty five": 45, "sixty": 60, "ninety": 90}
_NUM = r"(\d+(?:\.\d+)?|" + "|".join(sorted(map(re.escape, WORDS), key=len, reverse=True)) + r")"


def _n(text: str) -> float:
    return float(WORDS.get(text.lower(), text))


def extract(answer: str, unit: str) -> list:
    """Every value of `unit` the answer states, in our constants' units."""
    a = answer.lower()
    if unit == "money":
        return [round(float(m) * 100) for m in re.findall(r"\$\s?(\d+(?:\.\d{1,2})?)", a)] + [
            round(_n(m) * 100) for m in re.findall(_NUM + r"\s?(?:dollars|usd)\b", a)]
    if unit == "days":
        return [int(_n(m)) for m in re.findall(_NUM + r"[\s-]?(?:calendar\s)?days?\b", a)]
    if unit == "years":
        found = [int(_n(m)) for m in re.findall(_NUM + r"[\s-]?years?\b", a)]
        return found + ([1] if re.search(r"\b(?:a|one) full year\b|\bwithin a year\b", a) else [])
    if unit == "percent":
        return [round(_n(m) * 100) for m in re.findall(_NUM + r"\s?(?:%|percent\b)", a)]
    if unit == "count":
        return [int(_n(m)) for m in re.findall(_NUM + r"\s(?:\w+\s)?returns?\b", a)]
    if unit == "channel":
        return re.findall(r"#?\b[a-z]+(?:-[a-z]+)+\b", a)
    raise ValueError(unit)


def judge(check: Check, answer: str) -> tuple[str, list]:
    """confirmed | disagreement | not_stated, with the values heard."""
    heard = extract(answer, check.unit)
    if check.unit == "channel":
        heard = [h for h in heard if "approval" in h]
        if not heard:
            return "not_stated", []
        return ("confirmed" if check.expected in heard else "disagreement"), heard
    if not heard:
        return "not_stated", []
    return ("confirmed" if check.expected in heard else "disagreement"), heard


# ---- the conversation ------------------------------------------------------------------------
def _fold(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


SECRET_KEY = re.compile(r"token|secret|password|api_?key|authorization", re.I)


def scrub(value):
    """A copy without any field whose name looks like a credential."""
    if isinstance(value, dict):
        return {k: ("[removed]" if SECRET_KEY.search(str(k)) else scrub(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value


def key_names(value, depth: int = 2, prefix: str = "") -> list[str]:
    """Key names (never values) of a response, two levels deep: a.b, a[].b."""
    out: list[str] = []
    if isinstance(value, dict):
        for k, v in value.items():
            name = f"{prefix}{k}"
            out.append(name)
            if depth > 1:
                out += key_names(v, depth - 1, f"{name}.")
    elif isinstance(value, list) and value:
        out += key_names(value[0], depth, prefix.rstrip(".") + "[].")
    return out


def _people(view) -> list:
    """The people `view` lists: "personas" in Sim Hours' view, "people" in the guide."""
    if not isinstance(view, dict):
        return []
    for key in ("personas", "people"):
        if isinstance(view.get(key), list):
            return view[key]
    return []


def save_view(client, conversations: Path, run_id: str, order_id: str) -> dict:
    """Discovery for a client we have no builder for: call view and save the brief
    and the people to conversations/<run_id>.jsonl. No questions are asked."""
    row = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "run_id": run_id, "order_id": order_id, "kind": "view"}
    try:
        view = client.view()
        view = view if isinstance(view, dict) else {}
        people = _people(view)
        row.update(phase=view.get("phase"), brief=view.get("brief"),
                   people=[{k: p.get(k) for k in ("id", "display_name", "role")}
                           for p in people if isinstance(p, dict)])
    except Exception as e:
        row["outcome"] = f"error: {type(e).__name__}: {str(e)[:200]}"
    conversations.parent.mkdir(parents=True, exist_ok=True)
    with open(conversations, "a") as f:
        f.write(json.dumps(row) + "\n")
    return row


def persona_ids(view: dict) -> dict[str, str]:
    """rosa/tomas/ivy/sam -> the persona_id `view` lists for them (else the key itself)."""
    people = _people(view)
    out = {}
    for key in PERSONAS:
        match = None
        for p in people:
            if not isinstance(p, dict):
                continue
            pid = str(p.get("id") or p.get("persona_id") or "")
            name = _fold(str(p.get("display_name") or p.get("name") or ""))
            if _fold(pid) == key or _fold(pid).startswith(key) or name.split(" ")[:1] == [key]:
                match = pid
                break
        out[key] = match or key
    return out


def _answer_text(res) -> str:
    if isinstance(res, str):
        return res
    if isinstance(res, dict):
        for k in ("answer", "text", "reply", "message"):
            if isinstance(res.get(k), str):
                return res[k]
    return json.dumps(res)


@dataclass
class Discovery:
    client: object                      # FactoryWorld-like: view(), ask_person(id, q)
    conversations: Path                 # conversations/<run_id>.jsonl
    mold_path: Path                     # mold/halden.yaml
    run_id: str
    order_id: str
    policy: PolicyConfig = V1
    log_rows: list[dict] = field(default_factory=list)
    view_sample: Path | None = None     # docs/world-samples/halden-2.0.0/view.json

    def _log(self, row: dict) -> None:
        row = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "run_id": self.run_id, "order_id": self.order_id, **row}
        self.log_rows.append(row)
        self.conversations.parent.mkdir(parents=True, exist_ok=True)
        with open(self.conversations, "a") as f:
            f.write(json.dumps(row) + "\n")

    def _ask(self, persona: str, ids: dict, qid: str, area: str, text: str,
             via: str | None = None) -> dict | None:
        """One ask_person, logged. None once the budget is spent or the phase closed."""
        if self._closed or self._asked >= MAX_QUESTIONS:
            return None
        self._asked += 1
        t0 = time.monotonic()
        try:
            answer = _answer_text(self.client.ask_person(ids.get(persona, persona), text))
            outcome = "answered"
        except Exception as e:
            answer, outcome = "", f"error: {type(e).__name__}: {str(e)[:200]}"
        earlier = [r["answer"] for r in self.log_rows if r.get("kind") == "ask_person"
                   and r["persona"] == persona and r["question_id"] != qid]
        row = {"kind": "ask_person", "persona": persona, "persona_id": ids.get(persona, persona),
               "question_id": qid, "area": area, "question": text, "answer": answer,
               "outcome": outcome, "deflected": outcome != "answered" or is_deflection(
                   answer, earlier) or points_elsewhere(answer, persona, self._names),
               "seconds": round(time.monotonic() - t0, 3)}
        if via:
            row["via"] = via
        self._log(row)
        if "phase_closed" in outcome:
            self._closed = True   # discovery is over for this run
        return row

    def _save_view(self, view) -> None:
        """view's full response, for learning its shape (no tokens or secrets)."""
        if self.view_sample is None:
            return
        try:
            self.view_sample.parent.mkdir(parents=True, exist_ok=True)
            self.view_sample.write_text(json.dumps(scrub(view), indent=2, default=str) + "\n")
        except OSError as e:
            log.warning("view sample not saved: %s", type(e).__name__)

    def run(self) -> dict:
        """view, ask every question, write the mold. Returns a summary for the ledger."""
        try:
            view = self.client.view()
            self._save_view(view)
            people = [p for p in _people(view) if isinstance(p, dict)
                      and (p.get("id") or p.get("persona_id"))]
            row = {"kind": "view", "phase": view.get("phase") if isinstance(view, dict) else None,
                   "people": [{k: p.get(k) for k in ("id", "display_name", "role")}
                              for p in people]}
            if not people:
                keys = key_names(view)
                log.warning("DISCOVERY: view lists no people we can parse; asking %s by their "
                            "brief ids. view keys: %s", ", ".join(PERSONAS), keys)
                row.update(fallback="brief persona ids", view_keys=keys)
            self._log(row)
        except Exception as e:
            view = {}
            self._log({"kind": "view", "outcome": f"error: {type(e).__name__}: {str(e)[:200]}",
                       "fallback": "brief persona ids"})
        ids = persona_ids(view)   # a persona not found in view keeps its brief id
        names = self._names = _display_names(view)
        self._asked, self._closed = 0, False
        # 1. Each person's own suggested questions first (view lists them).
        for key, questions in suggested_questions(view).items():
            for n, text in enumerate(questions, 1):
                self._ask(key, ids, f"suggested-{key}-{n}", "suggested", text)
        # 2. One question per rule, to the person who owns it; a deflection is followed
        #    once: to the person the answer names, else rephrased to name the rule.
        for q in QUESTIONS:
            row = self._ask(q.persona, ids, q.qid, q.area, q.text)
            if row is None or not row["deflected"]:
                continue
            other = named_persona(row["answer"], q.persona, names)
            if other:
                self._ask(other, ids, q.qid, q.area, q.text, via=f"named by {q.persona}")
            elif q.followup:
                self._ask(q.persona, ids, q.qid, q.area, q.followup, via="followup")
        asked = self._asked
        mold = self.build_mold()
        self.mold_path.parent.mkdir(parents=True, exist_ok=True)
        self.mold_path.write_text(to_yaml(mold))
        for flag in mold["flags"]:
            log.warning("DISCOVERY DISAGREEMENT %s: ours %s, %s said %s (%s)", flag["constant"],
                        flag["ours"], flag["persona"], flag["heard"], flag["question_id"])
        return {"asked": asked, "answered": sum(r.get("outcome") == "answered"
                                                for r in self.log_rows),
                "confirmed": sum(e["status"] == "confirmed" for e in mold["constants"].values()),
                "defaults": sum(e["status"] == "default" for e in mold["constants"].values()),
                "disagreements": len(mold["flags"])}

    def build_mold(self) -> dict:
        # Per question, its best answer: a real one over a deflection, else the last.
        answers: dict[str, dict] = {}
        for r in self.log_rows:
            if r.get("kind") != "ask_person" or r["question_id"].startswith("suggested-"):
                continue
            best = answers.get(r["question_id"])
            if best is None or best.get("deflected", False) or not r.get("deflected", False):
                if best is None or best.get("deflected", False):
                    answers[r["question_id"]] = r
        by_q = {q.qid: q for q in QUESTIONS}
        consts = _constants(self.policy)
        entries: dict[str, dict] = {}
        flags: list[dict] = []
        for name, value in consts.items():
            heard_from = []
            for qid, row in answers.items():
                for check in by_q[qid].checks:
                    if check.constant != name or row["outcome"] != "answered":
                        continue
                    verdict, heard = judge(Check(name, check.unit, value), row["answer"])
                    if verdict != "not_stated":
                        heard_from.append((verdict, heard, row))
            disagree = [h for h in heard_from if h[0] == "disagreement"]
            agree = [h for h in heard_from if h[0] == "confirmed"]
            if disagree:
                status = "disagreement"
                verdict, heard, row = disagree[0]
                reason = (f"{row['persona']} ({row['question_id']}) said {heard}; we keep "
                          f"{value} until a person or a change order decides")
                flags.append({"constant": name, "ours": value, "heard": heard,
                              "persona": row["persona"], "question_id": row["question_id"],
                              "answer": row["answer"][:300]})
            elif agree:
                status = "confirmed"
                _, heard, row = agree[0]
                others = [h for h in heard if h != value]
                reason = f"{row['persona']} confirmed it ({row['question_id']})" + (
                    f"; the answer also mentions {others}" if others else "")
            else:
                status, row = "default", None
                reason = f"no answer stated a value; {DEFAULT_REASONS[name]}"
            entries[name] = {"value": value, "unit": UNITS[name], "status": status,
                             "reason": reason,
                             **({"answer": row["answer"][:300]} if row else {})}
        areas = {}
        for q in QUESTIONS:
            row = answers.get(q.qid)
            areas[q.area] = {"asked": (row or {}).get("persona", q.persona), "question_id": q.qid,
                             "answer": (row or {}).get("answer", "")[:400] or None,
                             "outcome": (row or {}).get("outcome", "not asked"),
                             "real_answer": bool(row) and not row.get("deflected", True)}
        suggested = [{"persona": r["persona"], "question": r["question"],
                      "answer": r["answer"][:400], "real_answer": not r.get("deflected", True)}
                     for r in self.log_rows if r.get("kind") == "ask_person"
                     and r["question_id"].startswith("suggested-")]
        behaviours = {}
        for name, b in BEHAVIOURS.items():
            row = answers.get(b["question_id"])
            behaviours[name] = {"behaviour": b["behaviour"], "status": "default",
                                "reason": b["reason"],
                                **({"answer": row["answer"][:300]}
                                   if row and row.get("outcome") == "answered" else {})}
        return {
            "product": "halden-trail",
            "client": "Halden Trail",
            "run_id": self.run_id,
            "order_id": self.order_id,
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "built_by": "factory/discovery.py (plain code; answers read as data)",
            "conversation": str(self.conversations.name),
            "questions_asked": len(answers),
            "policy_version": self.policy.version,
            "constants": entries,
            "open_questions": self.open_questions(),
            "behaviours": behaviours,
            "suggested_questions": suggested,
            "areas": areas,
            "flags": flags,
        }


    def open_questions(self) -> dict:
        """The two answers fix 5 waits on, verbatim, with code's reading of them and what
        the desk does today. Nothing is changed from them automatically."""
        def rows(qid):
            return [{"asked": r["persona"], "question": r["question"],
                     "answer": r["answer"][:600], "real_answer": not r.get("deflected", True)}
                    for r in self.log_rows if r.get("question_id") == qid]
        r11 = rows(OPEN_R11_COUNT)
        return {
            "r11_count_includes_this_return": {
                "question_id": OPEN_R11_COUNT,
                "answers": r11,
                "reading": read_r11_count([a["answer"] for a in r11 if a["real_answer"]]),
                "desk_today": "counts only the help desk's earlier returns (this return not "
                              "added): more than 3 earlier returns goes to a person",
                "decide_after_run": True},
            "after_a_rejected_approval": {
                "question_id": OPEN_REJECTED,
                "answers": rows(OPEN_REJECTED),
                "desk_today": "internal note, ticket handed to a person (with_person); no "
                              "reply to the customer",
                "decide_after_run": True},
        }


# ---- deflections, people, readings -------------------------------------------------------
DEFLECTION = [re.compile(p, re.I) for p in (
    r"\bask me about\b", r"^\s*i can walk you through\b", r"^\s*at \d{1,2}:\d{2}\b",
    r"\bnot (really )?my (area|department)\b", r"\bi (don'?t|do not) (know|handle)\b",
    r"\bask (someone|somebody) else\b")]
RULE_TAG = re.compile(r"\bR\d{1,2}\b")


def is_deflection(answer: str, earlier: list[str] = ()) -> bool:
    """No real answer: empty, a pointer elsewhere ("Ask me about approvals..."), a
    background event ("At 09:00: ..."), or the same canned text this person gave to
    another question."""
    a = (answer or "").strip()
    if not a:
        return True
    if a in [e.strip() for e in earlier]:
        return True
    if RULE_TAG.search(a) and not re.match(r"^\s*at \d{1,2}:\d{2}\b", a):
        return False
    return any(p.search(a) for p in DEFLECTION)


POINTER = re.compile(r"\b(ask|talk to|check with|speak (to|with)|that'?s (one )?for|"
                     r"belongs to|owns|is (the one|who))\b", re.I)


def points_elsewhere(answer: str, current: str, names: dict[str, str]) -> bool:
    """"Ask Tomás, he owns that": the answer sends us to another of the four people."""
    a = answer or ""
    return (not RULE_TAG.search(a) and bool(POINTER.search(a))
            and named_persona(a, current, names) is not None)


def _display_names(view) -> dict[str, str]:
    """persona key -> its display name's first word, folded ("Tomás Reyes" -> "tomas")."""
    out = {}
    ids = persona_ids(view)
    for p in _people(view):
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or p.get("persona_id") or "")
        key = next((k for k, v in ids.items() if v == pid), None)
        name = _fold(str(p.get("display_name") or p.get("name") or "")).split(" ")[:1]
        if key and name and name[0]:
            out[key] = name[0]
    return out


def named_persona(answer: str, current: str, names: dict[str, str]) -> str | None:
    """Another person the answer points to ("ask Tomás", "that's Ivy's area")."""
    text = _fold(answer or "")
    for key in PERSONAS:
        if key == current:
            continue
        for word in {key, names.get(key, key)}:
            if re.search(rf"\b{re.escape(word)}\b", text):
                return key
    return None


def suggested_questions(view) -> dict[str, list[str]]:
    """persona key -> the suggested_questions view lists for that person."""
    ids = persona_ids(view)
    out: dict[str, list[str]] = {}
    for p in _people(view):
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or p.get("persona_id") or "")
        key = next((k for k, v in ids.items() if v == pid), None)
        qs = p.get("suggested_questions")
        if key and isinstance(qs, list):
            out[key] = [str(q)[:500] for q in qs if isinstance(q, str) and q.strip()]
    return out


def read_r11_count(answers: list[str]) -> str:
    """Code's reading of the R11-count answers: includes | excludes | unclear."""
    text = " ".join(answers).lower()
    inc = re.search(r"\b(this (one|return|request|ticket) (counts|is counted|is included)|"
                    r"including (this|the current|the new)|counts? (it|this one)|"
                    r"that'?s (4|four)|that is (4|four)|(yes|yep)\b.{0,40}\b(team|person)|"
                    r"comes? to (my|our) team|goes to (my|our) team|pass(ed)? (it )?to "
                    r"(a person|my team|us))", text)
    exc = re.search(r"\b(does ?n[o']?t count|not count|not included|exclud\w*|only (the )?"
                    r"(earlier|previous|past) returns|before this one|not more than 3|handle it "
                    r"(as usual|normally))", text)
    if inc and not exc:
        return "includes"
    if exc and not inc:
        return "excludes"
    return "unclear"


# ---- a small YAML writer (no dependency) ---------------------------------------------------
def _scalar(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(str(v), ensure_ascii=False)  # a JSON string is a valid YAML scalar


def to_yaml(value, indent: int = 0) -> str:
    pad = "  " * indent
    if isinstance(value, dict):
        if not value:
            return pad + "{}\n"
        out = []
        for k, v in value.items():
            if isinstance(v, (dict, list)) and v:
                out.append(f"{pad}{k}:\n{to_yaml(v, indent + 1)}")
            elif isinstance(v, (dict, list)):
                out.append(f"{pad}{k}: {'{}' if isinstance(v, dict) else '[]'}\n")
            else:
                out.append(f"{pad}{k}: {_scalar(v)}\n")
        return "".join(out)
    if isinstance(value, list):
        out = []
        for item in value:
            if isinstance(item, dict) and item:
                body = to_yaml(item, indent + 1)
                out.append(f"{pad}- {body.lstrip()}")
            else:
                out.append(f"{pad}- {_scalar(item)}\n")
        return "".join(out)
    return pad + _scalar(value) + "\n"
