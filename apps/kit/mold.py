"""The mold: what discovery learned about a client, as JSON-compatible YAML.

A mold is a JSON document (JSON is valid YAML), so it is read with the stdlib.
Fields the kit uses (all optional except product):

  product, client, run_id
  constants:  {name: {value, unit, status: confirmed|default|disagreement|unverified,
                      reason, sources: [...]}}
              money constants are int cents (unit "cents").
  approval:   {limit_cents, channel}       the code-enforced approval limit
  facts:      {name: {type: enum|bool|string|list|int, values: [...], describe}}
  rules:      [{id, area, text, sources: [...], status, reason}]
  deliveries: [{kind: "ticket.created" | "schedule.<job>" | ..., does, reads: [...]}]
  actions:    {kind: {tool, money: bool, describe}}    what decisions may do
  money_tools: [tool, ...]                  tools that move money (default below)
  change_hints: [...], open_questions: [...]

config(): the flat {name: value} view a policy gets (constants + approval).
"""
from __future__ import annotations

import json
from pathlib import Path

DEFAULT_MONEY_TOOLS = ("payments_refund", "payments_issue_credit", "payments_credit",
                       "payments_refund_line", "payments_credit_line")
DEFAULT_APPROVAL_CHANNEL = "approvals"


class MoldError(ValueError):
    pass


def load(path: str | Path) -> dict:
    text = Path(path).read_text()
    try:
        mold = json.loads(text)
    except json.JSONDecodeError as e:
        raise MoldError(f"{path}: not JSON-compatible YAML ({e})") from e
    return validate(mold)


def dump(mold: dict) -> str:
    return json.dumps(mold, indent=2, ensure_ascii=False, sort_keys=False) + "\n"


def validate(mold) -> dict:
    if not isinstance(mold, dict) or not mold.get("product"):
        raise MoldError("mold must be an object with a product")
    for name, c in (mold.get("constants") or {}).items():
        if not isinstance(c, dict) or "value" not in c:
            raise MoldError(f"constant {name} has no value")
        if c.get("unit") == "cents" and (not isinstance(c["value"], int)
                                         or isinstance(c["value"], bool)):
            raise MoldError(f"constant {name} is money and must be int cents")
    approval = mold.get("approval") or {}
    if "limit_cents" in approval and approval["limit_cents"] is not None and (
            not isinstance(approval["limit_cents"], int) or isinstance(approval["limit_cents"], bool)):
        raise MoldError("approval.limit_cents must be int cents")
    return mold


def config(mold: dict) -> dict:
    """Flat values for policy code: every constant's value, plus
    approval_limit_cents and approval_channel."""
    cfg = {name: c["value"] for name, c in (mold.get("constants") or {}).items()}
    approval = mold.get("approval") or {}
    if approval.get("limit_cents") is not None:
        cfg.setdefault("approval_limit_cents", approval["limit_cents"])
    cfg.setdefault("approval_channel", approval.get("channel") or DEFAULT_APPROVAL_CHANNEL)
    return cfg


def money_tools(mold: dict) -> set[str]:
    tools = set(mold.get("money_tools") or DEFAULT_MONEY_TOOLS)
    for spec in (mold.get("actions") or {}).values():
        if isinstance(spec, dict) and spec.get("money") and spec.get("tool"):
            tools.add(spec["tool"])
    return tools


def approval_limit(cfg: dict) -> int | None:
    v = cfg.get("approval_limit_cents")
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def lookback_days(mold: dict) -> int | None:
    """The look-back for history reads ("returns ... in the last 90 days"): the largest
    "last/past N days" in the rules, else None (a read needing it is then skipped)."""
    import re
    found = [int(m.group(1)) for r in (mold.get("rules") or []) if isinstance(r, dict)
             for m in re.finditer(r"\b(?:last|past|previous|within the last)\s+(\d{1,4})\s*days?",
                                  str(r.get("text") or ""), re.I)]
    return max(found) if found else None
