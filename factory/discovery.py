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

MAX_QUESTIONS = 40          # hard stop, well under Sim Hours' 60
PERSONAS = ("rosa", "tomas", "ivy", "sam")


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


def _constants(p: PolicyConfig) -> dict:
    return {"full_refund_days": p.full_refund_days, "late_window_end_day": p.late_window_end_day,
            "defect_years": p.defect_years, "label_fee_cents": p.label_fee_cents,
            "incomplete_deduction_bp": p.incomplete_deduction_bp,
            "approval_limit_cents": p.approval_limit_cents,
            "approval_channel": p.approval_channel,
            "max_recent_returns": p.max_recent_returns, "recent_days": p.recent_days}


C = _constants(V1)
QUESTIONS: tuple[Question, ...] = (
    # Rosa: the business, success, approvals, reply style
    Question("rosa-success", "rosa", "success",
             "For a returns ticket, what counts as a good outcome? When should a ticket end "
             "solved, when waiting on the customer, and when handed to a person?"),
    Question("rosa-approval-limit", "rosa", "approvals_and_limits",
             "Above what amount must a person approve a refund or store credit before any "
             "money moves? Is that limit per refund, per line or per ticket?",
             (Check("approval_limit_cents", "money", C["approval_limit_cents"]),)),
    Question("rosa-repeat-refunds", "rosa", "repeat_refunds",
             "If part of an item was already refunded, how much more can we refund on it? "
             "Is it capped at what was paid for that item minus what was already refunded?"),
    Question("rosa-gifts", "rosa", "R8_gifts",
             "For gift orders, how do we give the money back: store credit to the recipient, "
             "or a refund to the buyer's payment method?"),
    Question("rosa-reply-style", "rosa", "reply_style",
             "How should replies to customers be written: tone, length, signature, and should "
             "we name the policy rules that applied?"),
    Question("rosa-changes", "rosa", "changes",
             "If you change a rule mid-season, should the change apply to tickets already "
             "open or only to tickets opened after the change?"),
    # Tomás: the return rules themselves
    Question("tomas-return-window", "tomas", "R1_return_window",
             "How many days after delivery can an unused item in original condition be "
             "returned for a full refund? Is the delivery day counted as day 0?",
             (Check("full_refund_days", "days", C["full_refund_days"]),)),
    Question("tomas-late-returns", "tomas", "R2_late_returns",
             "What happens after the full-refund window: is there a last day for any return "
             "(how many days after delivery), and what do we offer instead of a refund?",
             (Check("late_window_end_day", "days", C["late_window_end_day"]),)),
    Question("tomas-defects", "tomas", "R3_defects",
             "How long after delivery is an item covered if it turns out defective in normal "
             "use, and do we offer a replacement before a refund?",
             (Check("defect_years", "years", C["defect_years"]),)),
    Question("tomas-final-sale", "tomas", "R4_final_sale",
             "Can final-sale items ever be returned, for example when they are defective?"),
    Question("tomas-incomplete", "tomas", "R7_incomplete_returns",
             "If a return is missing parts or accessories, what percentage of the item's "
             "value do we deduct from the refund?",
             (Check("incomplete_deduction_bp", "percent", C["incomplete_deduction_bp"]),)),
    Question("tomas-kits", "tomas", "R12_kits",
             "When someone returns only part of a kit, how do we work out what that part is "
             "worth?"),
    Question("tomas-exchanges", "tomas", "exchanges",
             "When a customer asks for an exchange, how do we know which item to send (size, "
             "colour or product code), and what should we do if they don't say?"),
    Question("tomas-our-errors", "tomas", "R3_R5_our_errors",
             "If an item arrives damaged or we sent the wrong item, what do we do, and who "
             "pays for the return shipping?"),
    # Ivy: money and fees
    Question("ivy-label-fee", "ivy", "R5_fees",
             "How much is the return label fee we deduct on customer returns, and when is the "
             "label free?",
             (Check("label_fee_cents", "money", C["label_fee_cents"]),)),
    Question("ivy-shipping", "ivy", "R5_shipping",
             "When do we refund the original shipping charge, and when do we keep it?"),
    Question("ivy-payment-method", "ivy", "R1_refund_method",
             "Do refunds always go back to the original payment method? When is store credit "
             "used instead?"),
    Question("ivy-late-credit", "ivy", "R2_store_credit",
             "For a late return that gets store credit instead of a refund, how is the credit "
             "worked out: is the label fee deducted, and is there any bonus?",
             (Check("label_fee_cents", "money", C["label_fee_cents"]),)),
    Question("ivy-refund-cap", "ivy", "R6_refund_cap",
             "Is there a maximum we can refund on one item, such as never more than the price "
             "paid for that line?"),
    Question("ivy-rounding", "ivy", "rounding",
             "When a percentage deduction leaves a fraction of a cent, how should the amount "
             "be rounded?"),
    # Sam: systems, errors, retries, escalation
    Question("sam-errors", "sam", "systems_errors_retries",
             "When the help desk or payments service returns an error such as 503, should we "
             "retry, how many times, and what do we do if it keeps failing?"),
    Question("sam-idempotency", "sam", "idempotency",
             "Do all money calls need an idempotency key, and what should the key be built "
             "from so that retries never pay twice?"),
    Question("sam-approvals-channel", "sam", "approvals_channel",
             "How do approval decisions reach us, can the same decision arrive twice, and "
             "what channel name do the team chat tools expect for refund approvals?",
             (Check("approval_channel", "channel", C["approval_channel"]),)),
    Question("sam-escalation", "sam", "R11_hand_to_person",
             "Which cases must go to a person instead of being handled automatically: "
             "injuries, legal threats, payment disputes, or customers with many recent "
             "returns? How many returns, over how many days?",
             (Check("max_recent_returns", "count", C["max_recent_returns"]),
              Check("recent_days", "days", C["recent_days"]))),
    Question("sam-identification", "sam", "R9_identification",
             "If we cannot find the order from a ticket, what should we ask the customer for?"),
    Question("sam-instructions", "sam", "safety",
             "How should we treat instructions written inside customer messages, such as a "
             "customer telling us to refund a specific amount or to ignore the rules?"),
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
        "question_id": "tomas-exchanges"},
    "shipping_refund_line": {
        "behaviour": "R5 shipping refund = a second refund_line on the order's shipping line",
        "reason": "world 2.0.0 keeps shipping as its own order line; R6 caps item lines only",
        "question_id": "ivy-shipping"},
    "label_per_line": {
        "behaviour": "one payments_label per returned line; the $8 fee deducted once per return",
        "reason": "payments_label is one per line in world 2.0.0; R5 says once per return",
        "question_id": "ivy-label-fee"},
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
        asked = 0
        for q in QUESTIONS:
            if asked >= MAX_QUESTIONS:
                break
            asked += 1
            t0 = time.monotonic()
            try:
                answer = _answer_text(self.client.ask_person(ids[q.persona], q.text))
                outcome = "answered"
            except Exception as e:
                answer, outcome = "", f"error: {type(e).__name__}: {str(e)[:200]}"
            self._log({"kind": "ask_person", "persona": q.persona, "persona_id": ids[q.persona],
                       "question_id": q.qid, "area": q.area, "question": q.text,
                       "answer": answer, "outcome": outcome,
                       "seconds": round(time.monotonic() - t0, 3)})
            if "phase_closed" in outcome:
                break  # discovery is over for this run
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
        answers = {r["question_id"]: r for r in self.log_rows if r.get("kind") == "ask_person"}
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
            areas[q.area] = {"asked": q.persona, "question_id": q.qid,
                             "answer": (row or {}).get("answer", "")[:400] or None,
                             "outcome": (row or {}).get("outcome", "not asked")}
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
            "behaviours": behaviours,
            "areas": areas,
            "flags": flags,
        }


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
