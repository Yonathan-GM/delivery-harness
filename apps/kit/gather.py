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


def _fill(out: dict, key: str, value: str) -> None:
    if out.get(key) in (None, ""):
        out[key] = value


def harvest(value, out: dict, depth: int = 0) -> None:
    """Scalar *_id / id fields (and customer emails) from an answer, first seen wins."""
    if depth > 3:
        return
    if isinstance(value, dict):
        for k, v in value.items():
            k = str(k)
            if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v):
                # an empty slot (variables start with subscription_id=None) is filled
                if ID_KEY.match(k) and k != "idempotency_key":
                    _fill(out, k, str(v))
                elif k in ("email", "customer_email"):
                    _fill(out, "email", str(v))
                elif k in ("customer", "week", "sku", "plan"):
                    _fill(out, k, str(v))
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
        name_ids(args, out[name], variables)
        harvest(out[name], variables)

    def try_ids(tool: str, schema: dict) -> None:
        """A read whose one missing argument is an id nothing carried (Larkspur run 2:
        orders_get_subscription(subscription_id), while deliveries carry only order and
        customer ids): try the ids we have, order first. Reads change nothing; the first
        answer without an error is kept, and the id in it is named after the argument."""
        nonlocal calls
        missing = [n for n in (schema.get("required") or []) if _auto_args(
            {"required": [n], "properties": schema.get("properties") or {}}, variables) is None]
        if len(missing) != 1 or not missing[0].endswith("_id"):
            return
        tried = set()
        for cand in ("order_id", "customer_id", "customer"):
            value = variables.get(cand)
            if value in (None, "") or value in tried or len(tried) >= 2 or calls >= MAX_READS:
                continue
            tried.add(value)
            args = _auto_args(schema, {**variables, missing[0]: value})
            if args is None:
                continue
            calls += 1
            try:
                answer = world.call(tool, args)
            except WorldRefused:
                continue          # a wrong guess is not a failed read: nothing is kept
            if isinstance(answer, dict) and answer.get("error"):
                continue
            out[tool] = answer
            name_ids(args, answer, variables, guessed=missing[0])
            harvest(answer, variables)
            return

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
    # ids a write needs (subscription_skip(subscription_id)) that nothing carried
    needed = {n for t, sc in schemas.items() if not is_read(t, sc) and t not in SKIP
              for n in (sc.get("required") or []) if n.endswith("_id")}
    for tool, schema in sorted(schemas.items()):
        req = [n for n in (schema.get("required") or [])]
        if "_get" in tool and tool not in out and is_read(tool, schema) and \
                len(req) == 1 and req[0] in needed and req[0] not in ("approval_id",):
            try_ids(tool, schema)
    return out


def _record(answer):
    """The record in an answer: the answer itself, or its one nested dict
    ({"subscription": {...}, "world_status": "ok"})."""
    if not isinstance(answer, dict):
        return {}
    if "id" in answer:
        return answer
    inner = [v for v in answer.values() if isinstance(v, dict)]
    return inner[0] if len(inner) == 1 else answer


def name_ids(args: dict, answer, variables: dict, guessed: str | None = None) -> None:
    """Name the id of a read's answer after the argument that fetched it: a record
    fetched with subscription_id that says {"id": "sub_1"} gives subscription_id=sub_1
    (harvest alone keeps it as a bare "id"). A guessed argument value is replaced by
    the record's own id when it has one."""
    rec = _record(answer)
    for arg, value in (args or {}).items():
        if not str(arg).endswith("_id"):
            continue
        own = rec.get(arg) or rec.get("id")
        if guessed == arg:
            variables[arg] = str(own or value)
        elif variables.get(arg) in (None, ""):
            variables[arg] = str(own or value)
