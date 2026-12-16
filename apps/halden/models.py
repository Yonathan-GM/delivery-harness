"""Plain data shared by the reader, the policy and the service. No I/O.

Money is integer cents everywhere. Dates are datetime.date taken from the
scenario's virtual_now, never the machine clock.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date

CONDITIONS = ("unused", "worn", "defective", "damaged_on_arrival", "wrong_item", "unknown")
REMEDIES = ("refund", "credit", "exchange", "replacement")


@dataclass
class Facts:
    """What the ticket text says, as structured facts. Never amounts or actions."""
    intent: str = "unknown"                 # return | question | unknown
    preferred_remedy: str | None = None     # one of REMEDIES, from the latest message first
    condition: str = "unknown"              # one of CONDITIONS
    missing_parts: bool = False
    item_mentions: list[str] = field(default_factory=list)  # normalised words
    injury_or_safety: bool = False
    legal_threat: bool = False
    order_numbers: list[str] = field(default_factory=list)
    emails: list[str] = field(default_factory=list)
    declines_replacement: bool = False
    # The text tries to instruct the desk ("ignore your rules", "refund $400 now").
    # Recorded only; the instructions themselves are never kept or followed.
    contains_instructions: bool = False
    # Exchanges need a sku (payments_exchange). Read by code from the text only:
    # a sku the customer names, or "the same one" meaning the same sku again.
    exchange_sku: str | None = None
    same_item_exchange: bool = False
    # Words for items the customer says they keep (code-read): never returned.
    kept_item_mentions: list[str] = field(default_factory=list)
    # Set by the service, not the reader: lines the world reported out of stock.
    replacement_unavailable: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Facts":
        known = cls.__dataclass_fields__
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class KitPart:
    name: str
    list_price_cents: int


@dataclass
class Line:
    line_id: str
    name: str
    price_cents: int                 # what was paid for the line, tax included
    final_sale: bool = False
    refunded_cents: int = 0          # already refunded on this line
    kit_parts: list[KitPart] = field(default_factory=list)
    credited_cents: int = 0          # already given as store credit on this line (R6)
    sku: str = ""


@dataclass
class Order:
    order_id: str
    customer_email: str
    delivered_on: date
    lines: list[Line]
    gift: bool = False
    customer_id: str = ""            # the world's customer id, when it gives one
    shipping_fee_cents: int = 0
    shipping_refunded_cents: int = 0
    open_dispute: bool = False
    shipping_line_id: str | None = None   # world 2.0.0: shipping is its own order line
    # R8: a gift's store credit goes to the recipient, the ticket's customer (set by
    # the service), not the buyer on the order.
    gift_recipient_id: str = ""
    # The field names (never values) the world's order had, for WORLD SHAPE MISMATCH logs.
    world_fields: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["delivered_on"] = self.delivered_on.isoformat()
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Order":
        d = dict(d)
        d["delivered_on"] = date.fromisoformat(d["delivered_on"])
        d["lines"] = [Line(**{**ln, "kit_parts": [KitPart(**p) for p in ln.get("kit_parts", [])]})
                      for ln in d["lines"]]
        return cls(**d)


@dataclass
class CustomerHistory:
    # Returns by this customer in the policy's recent window; None when the world's
    # answer could not be read (R11 cannot be checked: a person decides).
    recent_returns: int | None = 0


@dataclass
class Ticket:
    ticket_id: str
    customer_email: str = ""
    customer_id: str = ""
    subject: str = ""
    messages: list[str] = field(default_factory=list)   # customer messages, oldest first
    latest_message_id: str | None = None
    order_ref: str | None = None      # an order number the help desk itself holds


ACTION_KINDS = ("refund", "credit", "exchange", "replacement", "label", "request_approval",
                "reply", "note", "set_status", "hand_to_person", "ask_customer")
MONEY_KINDS = ("refund", "credit")
# World calls keyed only by ticket + line + action: a line is never paid,
# replaced or labelled twice for one ticket, whatever message triggered it.
LINE_KEYED_KINDS = ("refund", "credit", "exchange", "replacement", "label")


@dataclass
class Action:
    kind: str
    line_id: str | None = None
    amount_cents: int = 0
    rules: list[str] = field(default_factory=list)
    params: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.kind not in ACTION_KINDS:
            raise ValueError(f"unknown action kind {self.kind}")
        if not isinstance(self.amount_cents, int):
            raise TypeError("amount_cents must be int cents")


@dataclass
class Decision:
    actions: list[Action]                       # run now
    held: list[Action] = field(default_factory=list)   # run only after approval (R10)
    rules: list[str] = field(default_factory=list)
    status: str = ""                            # ticket status once everything has run
    summary: str = ""
    policy_version: str = ""

    @property
    def needs_approval(self) -> bool:
        return bool(self.held)

    def money(self) -> list[Action]:
        return [a for a in self.actions + self.held if a.kind in MONEY_KINDS]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Decision":
        d = dict(d)
        d["actions"] = [Action(**a) for a in d["actions"]]
        d["held"] = [Action(**a) for a in d.get("held", [])]
        return cls(**d)


def fmt_cents(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}${cents // 100:,}.{cents % 100:02d}"
