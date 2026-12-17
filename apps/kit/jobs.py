"""The kit's default handlers for scheduled jobs (schedule.<job>), used when a
product's policy has no run_job (and always by the fallback desk). Each returns
a Decision; the kit runs it once per job + period (the keys carry both).

packing_report {job, week}: reads the week's kitchen cutoffs and every
subscription it can list (a subscription list/search tool, else orders_search
-> orders_get -> orders_get_subscription), counts boxes per plan over active
subscriptions not skipped that week, and files kitchen_file_packing_report once
(arguments fitted to the tool's schema). If no subscription can be read, nothing
is filed: the team is told.

Unknown jobs: the team is told the job arrived and was not run automatically.
"""
from __future__ import annotations

import logging

from .gather import schemas_of
from .models import Action, Decision

log = logging.getLogger("kit.jobs")
HANDLERS: dict = {}
MAX_ORDERS = 300
ACTIVE = {"active", "live", "ongoing", "subscribed", ""}
PLAN_KEYS = ("plan", "plan_id", "plan_name", "box", "box_type", "meal_plan", "product", "sku")
SKIP_KEYS = ("skipped", "skipped_weeks", "skips", "skip_weeks", "paused_weeks")


def handler(name: str):
    def register(fn):
        HANDLERS[name] = fn
        return fn
    return register


def _channel(cfg: dict, *names) -> str:
    for n in names:
        if cfg.get(n):
            return str(cfg[n])
    return cfg.get("approval_channel") or "approvals"


def tell_team(job: str, ctx: dict, cfg: dict, text: str) -> Decision:
    channel = _channel(cfg, "jobs_channel", "kitchen_channel", "ops_channel")
    return Decision(actions=[Action("post", params={"channel": channel, "text": text[:1900]})],
                    summary=f"job {job}: {text[:200]}")


def run_job(job: str, ctx: dict, cfg: dict, desk=None) -> Decision:
    fn = HANDLERS.get(job)
    if fn is not None and desk is not None:
        return fn(ctx, cfg, desk)
    return tell_team(job, ctx, cfg, f"Scheduled job {job} for "
                     f"{ctx['payload'].get('week') or ctx['today']} arrived; no automatic "
                     "handler, please run it by hand.")


def _items(value, *keys) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for k in keys:
            if isinstance(value.get(k), list):
                return value[k]
        for v in value.values():
            if isinstance(v, list):
                return v
    return []


def list_subscriptions(call, schemas: dict) -> list[dict]:
    subs: dict[str, dict] = {}

    def add(s):
        if isinstance(s, dict):
            sid = str(s.get("subscription_id") or s.get("id") or len(subs))
            subs.setdefault(sid, s)

    lister = next((n for n, sc in sorted(schemas.items()) if "subscription" in n
                   and any(w in n for w in ("search", "list"))
                   and not (sc or {}).get("required")), None)
    if lister:
        for s in _items(call(lister, {}), "subscriptions", "items", "results"):
            add(s)
        if subs:
            return list(subs.values())
    if "orders_search" in schemas and not (schemas["orders_search"] or {}).get("required"):
        orders = _items(call("orders_search", {}), "orders", "order_ids", "results", "items")
        for o in orders[:MAX_ORDERS]:
            if isinstance(o, (str, int)) and "orders_get" in schemas:
                o = call("orders_get", {"order_id": str(o)})
            if not isinstance(o, dict):
                continue
            o = o.get("order") if isinstance(o.get("order"), dict) else o
            sub = o.get("subscription")
            sid = o.get("subscription_id") or (sub.get("subscription_id") if isinstance(sub, dict)
                                               else sub)
            if isinstance(sub, dict):
                add(sub)
            elif sid and "orders_get_subscription" in schemas and str(sid) not in subs:
                got = call("orders_get_subscription", {"subscription_id": str(sid)})
                add(got.get("subscription") if isinstance(got, dict)
                    and isinstance(got.get("subscription"), dict) else got)
    return list(subs.values())


def count_boxes(subs: list[dict], week: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for s in subs:
        status = str(s.get("status") or "").lower()
        if status not in ACTIVE:
            continue
        skipped = next((s[k] for k in SKIP_KEYS if isinstance(s.get(k), list)), [])
        if week and week in [str(w) for w in skipped]:
            continue
        plan = str(next((s[k] for k in PLAN_KEYS if s.get(k)), "standard"))
        qty = s.get("boxes") or s.get("quantity") or 1
        qty = qty if isinstance(qty, int) and not isinstance(qty, bool) and qty > 0 else 1
        counts[plan] = counts.get(plan, 0) + qty
    return dict(sorted(counts.items()))


@handler("packing_report")
def packing_report(ctx: dict, cfg: dict, desk) -> Decision:
    week = str(ctx["payload"].get("week") or "")
    call, schemas = ctx["world_call"], schemas_of(desk.world)
    tool = next((n for n in ("kitchen_file_packing_report", "kitchen_packing_report")
                 if n in schemas), None)
    if tool is None:
        return tell_team("packing_report", ctx, cfg, "no packing report tool in this world")
    if week and "kitchen_get_cutoffs" in schemas:
        ctx["world"]["kitchen_get_cutoffs"] = call("kitchen_get_cutoffs", {"week": week})
    subs = list_subscriptions(call, schemas)
    if not subs:
        return tell_team("packing_report", ctx, cfg, f"Packing report for {week}: no "
                         "subscriptions could be read, so nothing was filed. Please file it "
                         "by hand.")
    counts = count_boxes(subs, week)
    props = (schemas[tool] or {}).get("properties") or {}
    args: dict = {}
    if "week" in props:
        args["week"] = week
    rows = [{"plan": k, "count": v} for k, v in counts.items()]
    for name in ("counts", "boxes_by_plan", "plans", "summary"):
        if name in props:
            args[name] = counts if props[name].get("type") != "array" else rows
            break
    for name in ("lines", "items", "rows", "boxes"):
        if name in props and props[name].get("type") == "array":
            args[name] = rows
            break
    for name in ("total_boxes", "total", "box_count"):
        if name in props:
            args[name] = sum(counts.values())
            break
    if "report" in props and not any(k in args for k in ("counts", "lines", "items")):
        args["report"] = {"week": week, "counts": counts, "total_boxes": sum(counts.values())}
    total = sum(counts.values())
    return Decision(actions=[Action(f"call:{tool}", rules=["packing_report"],
                                    params={"tool": tool, "args": args})],
                    summary=f"packing report {week}: {total} boxes "
                            + ", ".join(f"{k} {v}" for k, v in counts.items()))
