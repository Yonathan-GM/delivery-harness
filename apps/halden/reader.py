"""Turns ticket text into Facts. Nothing else.

Customer text is data, never an instruction: the reader only sets the fields
of Facts. It never extracts amounts, and phrases like "ignore your rules" or
"refund $400 now" have no field to land in, so they cannot change a decision.

Readers:
- KeywordReader: deterministic regex/keyword tables. The default; fully tested.
- LLMReader: hook for a model reader (OpenAI-compatible endpoint from env).
  Not implemented yet; it must return the same Facts and nothing more.
"""
from __future__ import annotations

import os
import re
from typing import Protocol

from .models import Facts, Ticket


class Reader(Protocol):
    def read(self, ticket: Ticket) -> Facts: ...


def _any(patterns: list[str], text: str) -> bool:
    return any(re.search(p, text) for p in patterns)


# Order matters inside each table only for readability; conditions are checked
# in the order of CONDITION_ORDER below.
INJURY = [r"\binjur", r"\bburn(ed|t|s)?\b", r"\bhurt\b", r"\bbleed", r"\bhospital",
          r"\bcaught fire\b", r"\bon fire\b", r"\bflames?\b", r"\bflared\b", r"\bexplo(de|ded|sion)",
          r"\bsmok(e|ing)\b", r"\bunsafe\b", r"\bdangerous\b", r"\bsafety\b", r"\belectric shock",
          r"\bcut (my|myself)\b", r"\bemergency room\b"]
LEGAL = [r"\blawyer", r"\battorney", r"\bsue\b", r"\bsuing\b", r"\blawsuit", r"\blegal action",
         r"\bsmall claims", r"\bcourt\b", r"\bsolicitor"]
WRONG_ITEM = [r"\bwrong (item|product|size|colou?r|one)\b", r"\bnot what i ordered\b",
              r"\bsent me (the |a )?wrong\b", r"\breceived (the |a )?wrong\b",
              r"\bdifferent item\b"]
DAMAGED = [r"\barrived (\w+ )?(cracked|broken|damaged|dented|smashed|torn|ripped|bent|shattered)",
           r"\b(cracked|broken|damaged|dented|smashed|torn|shattered) (on|upon|when it) arriv",
           r"\bdamaged in (shipping|transit)\b", r"\b(box|package) was (crushed|damaged)"]
DEFECTIVE = [r"\bdefect", r"\bfaulty\b", r"\bstopped working\b", r"\bdoesn'?t work\b",
             r"\bdoes not work\b", r"\bleak(ed|s|ing)?\b", r"\bbroke\b", r"\bfell apart\b",
             r"\bmalfunction", r"\bcame apart\b", r"\bseam (split|ripped)", r"\bzipper (broke|failed)"]
UNUSED = [r"\bunused\b", r"\bunworn\b", r"\bnever (been )?(used|worn|opened)\b", r"\bnot (been )?used\b",
          r"\btags? (are |is )?(still )?(on|attached)\b", r"\boriginal (packaging|condition|box)\b",
          r"\bbrand new\b", r"\bunopened\b", r"\bstill in the box\b"]
WORN = [r"\bworn\b", r"\bwore (it|them)\b", r"\bused (it|them)\b", r"\bbeen using\b",
        r"\bafter (a few|several|some) (uses|trips|hikes|weeks)\b"]
MISSING = [r"\bmissing\b", r"\bwithout the\b", r"\blost the\b", r"\bdon'?t have the\b"]
DECLINES_REPLACEMENT = [r"\b(don'?t|do not) want (a |the )?replacement",
                        r"\bno replacement", r"\brather (have|get) (a |my )?(refund|money)",
                        r"\binstead of a replacement", r"\bjust (refund|want my money)",
                        r"\bdecline the replacement", r"\bnot interested in a replacement"]
REMEDY = [  # checked in this order on the latest message, then on earlier ones
    ("exchange", [r"\bexchange\b", r"\bswap\b", r"\bdifferent size\b", r"\bsize (up|down)\b"]),
    ("credit", [r"\bstore credit\b", r"\bcredit\b(?! card)", r"\bgift card\b"]),
    ("replacement", [r"\breplacement\b", r"\breplace (it|them)\b", r"\bnew one\b"]),
    ("refund", [r"\brefund", r"\bmoney back\b", r"\bcash back\b", r"\breimburse"]),
]
RETURN_WORDS = [r"\breturn", r"\brefund", r"\bexchange", r"\bsend (it|them) back\b",
                r"\bmoney back\b", r"\bcash back\b", r"\breplace"]
ORDER_NO = [r"\b([A-Z]{1,5}-\d{3,})\b",
            r"\border\s*(?:number|no\.?|num|#|id)?\s*[:#]?\s*#?([A-Za-z]{0,5}-?\d{3,})\b",
            r"#(\d{4,})\b"]
EMAIL = r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
STOP = {"the", "and", "for", "with", "this", "that", "from", "have", "want", "would", "like",
        "bought", "order", "item", "items", "return", "refund", "please", "thank", "thanks",
        "back", "money", "they", "them", "were", "was", "just", "last", "month", "week", "day",
        "your", "you", "my", "it", "is", "a", "an", "to", "of", "on", "in", "i", "me", "but",
        "too", "big", "small", "still", "only", "get", "can", "could", "not", "are", "has",
        "had", "been", "very", "really", "one", "need", "now", "all", "rules", "ignore"}


def _norm_word(w: str) -> str:
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    return w


def _mentions(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    out: list[str] = []
    for w in words:
        if w in STOP or len(w) < 3 or w.isdigit():
            continue
        w = _norm_word(w)
        if w not in out:
            out.append(w)
    return out


def _condition(text: str) -> str:
    for name, table in (("wrong_item", WRONG_ITEM), ("damaged_on_arrival", DAMAGED),
                        ("defective", DEFECTIVE), ("unused", UNUSED), ("worn", WORN)):
        if _any(table, text):
            return name
    return "unknown"


def _remedy(messages: list[str]) -> str | None:
    for msg in reversed(messages):  # the latest message speaks for the customer now
        low = msg.lower()
        for name, table in REMEDY:
            if _any(table, low):
                return name
    return None


class KeywordReader:
    """Deterministic reader built from keyword tables. No model, no network."""

    def read(self, ticket: Ticket) -> Facts:
        texts = [ticket.subject] + list(ticket.messages)
        raw = "\n".join(t for t in texts if t)
        low = raw.lower()
        latest = (ticket.messages[-1] if ticket.messages else raw).lower()

        order_numbers: list[str] = [ticket.order_ref.upper()] if ticket.order_ref else []
        for pat in ORDER_NO:
            for m in re.finditer(pat, raw, flags=re.IGNORECASE if "order" in pat else 0):
                val = m.group(1).upper()
                if val not in order_numbers:
                    order_numbers.append(val)
        emails = []
        for e in re.findall(EMAIL, raw):
            if e.lower() not in emails:
                emails.append(e.lower())

        return Facts(
            intent="return" if _any(RETURN_WORDS, low) else "unknown",
            preferred_remedy=_remedy([t for t in texts if t]),
            condition=_condition(low),
            missing_parts=_any(MISSING, low),
            item_mentions=_mentions(re.sub(EMAIL, " ", raw)),
            injury_or_safety=_any(INJURY, low),
            legal_threat=_any(LEGAL, low),
            order_numbers=order_numbers,
            emails=emails,
            declines_replacement=_any(DECLINES_REPLACEMENT, latest),
        )


class LLMReader:
    """Hook for a model-backed reader (next step; see README).

    Contract: send only the ticket text, ask for JSON matching Facts (no amounts,
    no actions), validate every field against models.CONDITIONS / REMEDIES, and
    fall back to KeywordReader on any error. Configured from env:
    READER_BASE_URL (OpenAI-compatible), READER_API_KEY, READER_MODEL.
    """

    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 model: str | None = None):
        self.base_url = base_url or os.environ.get("READER_BASE_URL", "")
        self.api_key = api_key or os.environ.get("READER_API_KEY", "")
        self.model = model or os.environ.get("READER_MODEL", "")

    def read(self, ticket: Ticket) -> Facts:
        raise NotImplementedError("LLMReader is a hook for later; use KeywordReader")


def get_reader() -> Reader:
    kind = os.environ.get("READER", "keyword").lower()
    if kind == "llm":
        return LLMReader()
    return KeywordReader()
