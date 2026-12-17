"""World reads before a decision, for a client whose tools we learned at run time.

Read tools are those that take no idempotency_key (they change nothing). Which
ones run:
- the mold's reads for the delivery kind, when it lists them:
  [{"name": "order", "tool": "orders_get", "args": {"order_id": "$order_id"}}]
  ("$x" takes the variable x; a read whose variables are missing is skipped);
- otherwise every "*_get*" read tool whose required arguments we have values for
  (order_id from the delivery, the ticket or the text; customer ids/emails;
  ids found in earlier answers), in two passes, at most MAX_READS calls.
Each answer is kept raw under its tool name; a refused read is kept as
{"error": ...}. Policies read these raw answers: shapes are recorded in samples.
"""
from __future__ import annotations

import logging
import re

from .world import WorldRefused

log = logging.getLogger("kit.gather")
MAX_READS = 10
ID_KEY = re.compile(r"^[a-z_]*id$")
SKIP = {"view", "ask_person", "practice_reset", "mark_build_complete", "report_change_live",
        "policy_list", "policy_read"}


def schemas_of(world) -> dict:
    adapter = getattr(world, "adapter", None)
    return dict(getattr(adapter, "schemas", {}) or {})


def is_read(name: str, schema: dict) -> bool:
    props = (schema or {}).get("properties") or {}
    return name not in SKIP and "idempotency_key" not in props


def harvest(value, out: dict, depth: int = 0) -> None:
    """Scalar *_id / id fields (and customer emails) from an answer, first seen wins."""
    if depth > 3:
        return
    if isinstance(value, dict):
        for k, v in value.items():
            k = str(k)
            if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v):
                if ID_KEY.match(k) and k != "idempotency_key":
                    out.setdefault(k, str(v))
                elif k in ("email", "customer_email"):
                    out.setdefault("email", str(v))
                elif k in ("customer", "week", "sku", "plan"):
                    out.setdefault(k, str(v))
            elif isinstance(v, (dict, list)):
                harvest(v, out, depth + 1)
    elif isinstance(value, list):
        for item in value[:5]:
            harvest(item, out, depth + 1)


def _resolve(args: dict, variables: dict) -> dict | None:
    out = {}
    for k, v in (args or {}).items():
        if isinstance(v, str) and v.startswith("$"):
            name = v[1:]
            if variables.get(name) in (None, ""):
                return None
            out[k] = variables[name]
        else:
            out[k] = v
    return out


ALIASES = {"customer": ("customer_id", "email"), "customer_id": ("customer",),
           "email": ("customer_email",), "id": ()}


def _auto_args(schema: dict, variables: dict) -> dict | None:
    props = (schema or {}).get("properties") or {}
    required = list((schema or {}).get("required") or [])
    if not required:
        return None          # list-everything tools are not called automatically
    args = {}
    for name in required:
        value = variables.get(name)
        for alias in ALIASES.get(name, ()):
            value = value if value not in (None, "") else variables.get(alias)
        if value in (None, ""):
            return None
        kind = (props.get(name) or {}).get("type")
        if kind == "integer":
            try:
                value = int(value)
            except (TypeError, ValueError):
                return None
        args[name] = value
    return args


def gather(world, variables: dict, reads: list | None = None, have: dict | None = None) -> dict:
    """{tool or read name: raw answer}, starting from `have` (answers already read).
    variables is updated with harvested ids."""
    out: dict = dict(have or {})
    for value in out.values():
        harvest(value, variables)
    schemas = schemas_of(world)
    calls = 0

    def run(name: str, tool: str, args: dict) -> None:
        nonlocal calls
        if calls >= MAX_READS or name in out:
            return
        calls += 1
        try:
            out[name] = world.call(tool, args)
        except WorldRefused as e:
            out[name] = {"error": str(e)[:300]}
            return
        harvest(out[name], variables)

    if reads:
        for spec in reads:
            if not isinstance(spec, dict) or not spec.get("tool"):
                continue
            tool = spec["tool"]
            if schemas and not is_read(tool, schemas.get(tool) or {}):
                log.warning("mold read %s is not a read tool; skipped", tool)
                continue
            args = _resolve(spec.get("args") or {}, variables)
            if args is not None:
                run(spec.get("name") or tool, tool, args)
        return out
    for _ in range(2):
        # *_get* reads first, then any other read whose required arguments we can fill
        # (a history read like helpdesk_customer_returns(customer, days) decides a
        # hand-off rule; run 01a283e4 refunded a frequent returner without reading it).
        for tool, schema in sorted(schemas.items(), key=lambda kv: ("_get" not in kv[0], kv[0])):
            if not is_read(tool, schema) or tool in out or "search" in tool or \
                    tool.endswith("_list"):
                continue
            args = _auto_args(schema, variables)
            if args is not None:
                run(tool, tool, args)
    return out
