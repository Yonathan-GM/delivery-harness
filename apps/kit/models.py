"""Plain data for any product built on the kit. No I/O.

Money is integer cents. Dates come from the delivery's virtual_now, never the clock.
A product's policy returns a Decision; the kit runs its actions (keys, retries,
approvals) and never decides amounts itself.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

# Kinds the kit itself knows how to send (a product's actions.py maps the rest).
BUILTIN_KINDS = ("reply", "note", "set_status", "hand_to_person", "ask_customer",
                 "request_approval", "post")


@dataclass
class Action:
    kind: str
    line_id: str | None = None          # the order line / item it is about, when any
    amount_cents: int = 0
    rules: list[str] = field(default_factory=list)
    params: dict = field(default_factory=dict)

    def __post_init__(self):
        if not isinstance(self.kind, str) or not self.kind:
            raise ValueError("action kind must be a non-empty string")
        if self.amount_cents is None:
            self.amount_cents = 0       # "no amount" on a non-money action (a built product
            #                             wrote None everywhere; floats are still refused)
        if not isinstance(self.amount_cents, int) or isinstance(self.amount_cents, bool):
            raise TypeError("amount_cents must be int cents")
        if self.amount_cents < 0:
            raise ValueError("amount_cents cannot be negative")

    # Readable as a dict too (action["kind"], action.get("params")): products and
    # builders treat actions either way.
    def get(self, key: str, default=None):
        return getattr(self, key, default)

    def __getitem__(self, key: str):
        if key not in self.__dataclass_fields__:
            raise KeyError(key)
        return getattr(self, key)


@dataclass
class Decision:
    actions: list[Action]                               # run now
    held: list[Action] = field(default_factory=list)    # run only after approval
    rules: list[str] = field(default_factory=list)
    status: str = ""
    summary: str = ""
    policy_version: str = ""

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
