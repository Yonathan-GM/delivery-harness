"""A product on the kit: mold.yaml + policy.py (pure decide) + actions.py (action -> tool).

Product directory (a checkout of the product repo):
  mold.yaml              JSON-compatible YAML (apps/kit/mold.py)
  product/policy.py      decide(facts, ctx, cfg) -> Decision | dict          (required)
                         run_job(job, ctx, cfg) -> Decision | dict           (optional)
                         decide_event(kind, ctx, cfg) -> Decision | dict     (optional)
  product/actions.py     to_call(action, subject, order_id) -> (tool, args) | None
                         None: the kit's own mapping for its built-in kinds
                         (reply, ask_customer, note, set_status, hand_to_person,
                         request_approval, post).

ProductDesk does everything else, the same way for every product:
- ticket.created: read the ticket, facts from the mold's schema (FactsReader),
  world reads (gather.py), decide, enforce the approval limit in code
  (guard), then run the actions with idempotency keys (BaseDesk.execute).
- schedule.* (or any payload with a "job"): one decision per job + week.
- approval.decided / refund.settled: the kit's approval flow and settlement log.
- The policy values in force for a ticket are those recorded for the time it
  was first seen (state.policy_for -> state.get_config), so a change order
  reaches every version, old ones included.
"""
from __future__ import annotations

import re
import hashlib
import importlib
import importlib.util
import json
import logging
import os
import sys
import time
from datetime import date
from pathlib import Path

from . import mold as moldlib
from .desk import DATA_ERRORS, BadRequest, BaseDesk
from .facts import FactsReader, schema_of as facts_schema_of
from .gather import gather, schemas_of
from .models import BUILTIN_KINDS, Action, Decision, fmt_cents
from .reader import reading_window
from .world import ServiceUnavailable, WorldRefused, WorldShapeError, first

log = logging.getLogger("kit.product")

CONFIG_WAIT_S = float(os.environ.get("KIT_CONFIG_WAIT_S", "30"))
PERSON_STATUS_WORDS = ("with_person", "escalated", "needs_human", "pending", "open")
SOLVED_WORDS = ("solved", "resolved", "closed", "done")
CANONICAL = {   # canonical argument -> field names it may go by in a world schema
    "ticket_id": ("ticket_id", "id"), "text": ("text", "body", "message", "note"),
    "status": ("status",), "channel": ("channel",), "subject": ("subject", "title"),
    "amount": ("amount", "amount_cents"), "reason": ("reason", "summary", "text"),
}


def parse_day(virtual_now) -> date:
    if not virtual_now:
        raise BadRequest("missing virtual_now")
    try:
        return date.fromisoformat(str(virtual_now)[:10])
    except ValueError as e:
        raise BadRequest(f"bad virtual_now {virtual_now!r}") from e


def ticket_view(raw, ticket_id: str) -> dict:
    """The ticket's text and ids from helpdesk_get_ticket, read tolerantly: the
    customer's message is the top-level text (routine tickets leave ticket.text
    empty), else messages, else the inner ticket's text/body."""
    raw = raw if isinstance(raw, dict) else {}
    inner = raw.get("ticket") if isinstance(raw.get("ticket"), dict) else raw
    text = raw.get("text") if isinstance(raw.get("text"), str) else ""
    if not text.strip():
        msgs = inner.get("messages") or raw.get("messages")
        if isinstance(msgs, list):
            parts = []
            for m in msgs:
                if isinstance(m, str):
                    parts.append(m)
                elif isinstance(m, dict) and str(first(m, "from", "author", "role",
                                                       default="customer")).lower() not in (
                        "agent", "support", "staff", "assistant", "internal"):
                    parts.append(str(first(m, "text", "body", "content", default="")))
            text = "\n\n".join(p for p in parts if p)
    if not text.strip():
        value = first(inner, "text", "body", "description", "message", default="")
        text = value if isinstance(value, str) else ""
    if not text.strip():
        raise WorldShapeError(f"ticket has no readable message text (ticket fields: "
                              f"{', '.join(sorted(map(str, raw))) or 'none'})")
    cust = inner.get("customer")
    email = str(first(inner, "customer_email", "email", "requester_email", default="") or "")
    cid = str(first(inner, "customer_id", default="") or "")
    if isinstance(cust, dict):
        email = email or str(first(cust, "email", default="") or "")
        cid = cid or str(first(cust, "id", "customer_id", default="") or "")
    elif isinstance(cust, str):
        email, cid = (email or cust, cid) if "@" in cust else (email, cid or cust)
    order = first(inner, "order_id", "order_number", "order") or first(raw, "order_id")
    if isinstance(order, dict):
        order = first(order, "order_id", "id", default=None)
    sub = first(inner, "subscription_id", "subscription", default=None)
    if isinstance(sub, dict):
        sub = first(sub, "subscription_id", "id", default=None)
    return {"ticket_id": str(first(raw, "ticket_id", default=None)
                             or first(inner, "ticket_id", "id", default=ticket_id)),
            "subject": str(first(inner, "subject", "title", default="") or ""),
            "text": text, "customer_id": cid, "customer_email": email.lower(),
            "order_id": str(order) if order else None,
            "subscription_id": str(sub) if sub else None,
            "kind": str(first(inner, "kind", "type", "category", "ticket_type", default="")
                        or "") or None,
            "status": first(inner, "status", default=None)}


def _ints(value, depth: int = 0):
    if depth > 6:
        return
    if isinstance(value, dict):
        for v in value.values():
            yield from _ints(v, depth + 1)
    elif isinstance(value, list):
        for v in value[:50]:
            yield from _ints(v, depth + 1)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        yield value


def grounded_amounts(world: dict | None, cfg: dict | None) -> set[int]:
    """Money amounts a desk may move: an integer the world reports (a line, a price, what
    is left), a mold constant (as cents, or units x100), a percent or basis-point share
    of a world amount, a constant times a world count, or the sum of two world amounts.
    Never a number from the customer's text (user decision after Larkspur run 2)."""
    w = {int(v) for v in _ints(world or {}) if v == int(v) and 0 < v < 10**9}
    c = [v for k, v in (cfg or {}).items() if k != "approval_limit_cents"
         for v in _ints(v)]
    out = set(w) | {a + b for a in w for b in w if len(w) <= 60}
    for v in c:
        out.update({int(v), int(round(v * 100))})
        if 0 < v <= 10000:
            out.update({int(x * v // 100) for x in w} | {int(x * v // 10000) for x in w})
        out.update({int(round(v * n)) for n in w if 0 < n <= 20}
                   | {int(round(v * 100 * n)) for n in w if 0 < n <= 20})
    return out


TYPE_FACTS = ("ticket_type", "intent", "type", "category", "kind")


def type_fact(schema: dict) -> str | None:
    """The mold's enum fact that names what a ticket is about (ticket_type, intent...)."""
    for name in TYPE_FACTS:
        spec = (schema or {}).get(name)
        if isinstance(spec, dict) and spec.get("values"):
            return name
    return None


def type_from_kind(kind: str | None, schema: dict, fact: str = "ticket_type") -> str | None:
    """The mold's ticket_type value for the world's own ticket kind (Larkspur run 2:
    the world tags tickets skip / pause / address / missing-item / swap; the reader
    gave no type, so the policy handed every ticket off). An exact match, else the
    enum value sharing the most words (address -> address_change, missing-item ->
    complaint_missing), else the kind itself."""
    if not kind:
        return None
    norm = re.sub(r"[^a-z0-9]+", "_", kind.lower()).strip("_")
    spec = schema.get(fact) if isinstance(schema, dict) else None
    values = [str(v) for v in (spec or {}).get("values") or []]
    if norm in values:
        return norm
    words = set(norm.split("_")) - {"item", "request", "ticket", "change"}
    best, score = None, 0
    for v in values:
        n = len(words & set(v.split("_")))
        if n > score:
            best, score = v, n
    return best or norm


_SECRET = re.compile(r"token|secret|password|api_?key|authori[sz]ation|card_number|iban", re.I)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"\+?\d[\d ()-]{7,}\d")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _phone(m):
    # dates and times are not phone numbers (run 2 stored delivered_at as "[phone]T10:00")
    return m.group(0) if _DATE.fullmatch(m.group(0)[:10]) else "[phone]"


def sanitised(value, depth: int = 0, budget: list | None = None):
    """A copy of world reads that is safe to keep with a decision: credential-like
    fields removed, emails and phone numbers masked, long strings cut, the whole
    capped (about 8 KB), so a run can be diagnosed from the state DB."""
    budget = budget if budget is not None else [8000]
    if budget[0] <= 0 or depth > 6:
        return "[cut]"
    if isinstance(value, dict):
        return {k: ("[removed]" if _SECRET.search(str(k)) else sanitised(v, depth + 1, budget))
                for k, v in list(value.items())[:40]}
    if isinstance(value, list):
        return [sanitised(v, depth + 1, budget) for v in value[:20]]
    if isinstance(value, str):
        text = _PHONE.sub(_phone, _EMAIL.sub("[email]", value))[:500]
        budget[0] -= len(text)
        return text
    budget[0] -= 8
    return value


def with_ids(ticket: dict, payload: dict, facts: dict | None) -> tuple[dict, dict]:
    """(ticket, ids): ids for the policy, best source first: the delivery's payload, then
    the ticket's own fields, then what the reader found in the text. Larkspur run 1 sent
    order_id only in the payload; the policy read the ticket's empty field and handed
    every refund to a person. The ticket handed to the policy carries the same ids."""
    facts = facts or {}
    ids: dict = {}
    for key in ("order_id", "subscription_id", "customer_id", "customer_email"):
        v = (payload or {}).get(key) or ticket.get(key)
        if not v and key == "order_id" and facts.get("order_numbers"):
            v = facts["order_numbers"][0]
        if v:
            ids[key] = str(v)
    return {**ticket, **ids}, ids


def as_decision(value) -> Decision:
    if isinstance(value, Decision):
        return value
    if isinstance(value, dict):
        return Decision.from_dict({"actions": [], **value})
    # a product's own Decision-like dataclass
    if hasattr(value, "actions"):
        return Decision(actions=[a if isinstance(a, Action) else Action(**vars(a))
                                 for a in value.actions],
                        held=[a if isinstance(a, Action) else Action(**vars(a))
                              for a in getattr(value, "held", [])],
                        rules=list(getattr(value, "rules", [])),
                        status=getattr(value, "status", ""),
                        summary=getattr(value, "summary", ""),
                        policy_version=getattr(value, "policy_version", ""))
    raise TypeError("policy must return a Decision or a dict")


def load_product(product_dir: str | Path):
    """(mold, policy module, actions module or None) from a product directory."""
    product_dir = Path(product_dir).resolve()
    mold = moldlib.load(product_dir / "mold.yaml")
    for name in [m for m in sys.modules if m == "product" or m.startswith("product.")]:
        del sys.modules[name]     # a fresh import per product dir (tests load several)
    # The package is loaded from this directory, never found on sys.path: a copy
    # loaded earlier (a mutant, another product) cannot stand in for it.
    pkg_dir = product_dir / "product"
    init = pkg_dir / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        "product", init if init.exists() else None, submodule_search_locations=[str(pkg_dir)])
    pkg = importlib.util.module_from_spec(spec)
    sys.modules["product"] = pkg
    if init.exists():
        spec.loader.exec_module(pkg)
    importlib.invalidate_caches()
    policy = importlib.import_module("product.policy")
    try:
        actions = importlib.import_module("product.actions")
    except ModuleNotFoundError:
        actions = None
    return mold, policy, actions


class ProductDesk(BaseDesk):
    def __init__(self, world, state, mold: dict, policy, actions=None, version: str = "1.0.0",
                 policy_version: str = "v1", reader: FactsReader | None = None,
                 samples_dir: str | Path | None = None):
        super().__init__(world, state, version, samples_dir)
        self.mold, self.policy_mod, self.actions_mod = mold, policy, actions
        self.key_prefix = str(mold.get("product") or "kit")[:40]
        self.policy_version = policy_version
        self.cfg = moldlib.config(mold)
        self.money_tools = moldlib.money_tools(mold)
        self.reader = reader or FactsReader(mold, state)
        state.save_config(policy_version, self.cfg)   # first writer wins: shared by versions

    # ------------------------------------------------------------ kit hooks
    @property
    def approval_channel(self) -> str:
        return self.cfg.get("approval_channel") or moldlib.DEFAULT_APPROVAL_CHANNEL

    def make_action(self, kind: str, **kw):
        return Action(kind, **kw)

    def line_keyed(self, action) -> bool:
        return self.is_money(action) or bool(action.params.get("once_per_line"))

    def is_money(self, action) -> bool:
        tool = self.tool_for(action)
        return tool in self.money_tools or bool(action.params.get("money"))

    def tool_for(self, action) -> str | None:
        try:
            mapped = self._mapped(action, "", None)
        except Exception:
            return None
        return mapped[0] if mapped else None

    def _mapped(self, action, subject, order_id):
        if action.kind.startswith("call:"):    # a direct world call (fallback desk, kit jobs)
            return action.params["tool"], dict(action.params.get("args") or {})
        if self.actions_mod is not None and hasattr(self.actions_mod, "to_call"):
            try:
                got = self.actions_mod.to_call(action, subject, order_id)
            except Exception:
                if action.kind not in BUILTIN_KINDS:
                    raise
                log.exception("product to_call failed for built-in %s; kit mapping used",
                              action.kind)
                got = None
            if got:
                return got
        spec = (self.mold.get("actions") or {}).get(action.kind)
        if isinstance(spec, dict) and spec.get("tool") and action.kind not in BUILTIN_KINDS:
            return spec["tool"], dict(action.params.get("args") or {})
        return self._builtin(action, subject)

    def _schema(self, tool: str) -> dict:
        return schemas_of(self.world).get(tool) or {}

    def _fit(self, tool: str, canonical: dict) -> dict:
        """Canonical args -> the tool's field names (as given when no schema is known)."""
        props = self._schema(tool).get("properties") or {}
        out = {}
        for name, value in canonical.items():
            if value is None:
                continue
            if not props:
                out[name] = value
                continue
            field = next((c for c in CANONICAL.get(name, (name,)) if c in props and c not in out),
                         None)
            if field:
                out[field] = value
        return out

    def _status(self, tool: str, wanted: str) -> str:
        enum = ((self._schema(tool).get("properties") or {}).get("status") or {}).get("enum")
        if not enum or wanted in enum:
            return wanted
        words = PERSON_STATUS_WORDS if wanted == "with_person" else (
            SOLVED_WORDS if wanted in SOLVED_WORDS else (wanted,))
        return next((w for w in words if w in enum), next((e for e in enum if wanted in e),
                                                          enum[0]))

    def _builtin(self, a, subject):
        p = a.params
        if a.kind in ("reply", "ask_customer"):
            return "helpdesk_reply", self._fit("helpdesk_reply",
                                               {"ticket_id": subject, "text": p["text"]})
        if a.kind == "note":
            tool = "helpdesk_note" if "helpdesk_note" in schemas_of(self.world) or not \
                schemas_of(self.world) else None
            if tool is None:   # no internal notes in this world: post to the team instead
                return "teamchat_post", self._fit("teamchat_post", {
                    "channel": p.get("channel") or self.cfg.get("escalation_channel")
                    or self.approval_channel, "text": f"[{subject}] {p['text']}"[:1900]})
            return tool, self._fit(tool, {"ticket_id": subject, "text": p["text"]})
        if a.kind in ("set_status", "hand_to_person"):
            wanted = "with_person" if a.kind == "hand_to_person" else p["status"]
            status = self._status("helpdesk_set_status", wanted)
            return "helpdesk_set_status", self._fit("helpdesk_set_status",
                                                    {"ticket_id": subject, "status": status})
        if a.kind == "request_approval":
            return "teamchat_request_approval", self._fit("teamchat_request_approval", {
                "channel": p.get("channel") or self.approval_channel, "subject": subject,
                "amount": a.amount_cents, "reason": p.get("summary") or p.get("reason") or ""})
        if a.kind == "post":
            return "teamchat_post", self._fit("teamchat_post", {
                "channel": p.get("channel") or self.approval_channel, "text": p["text"]})
        return None

    def call(self, action, subject, order_id, key):
        mapped = self._mapped(action, subject, order_id)
        if not mapped:
            raise ValueError(f"no world call for {action.kind}")
        tool, args = mapped
        schema_props = self._schema(tool).get("properties") or {}
        send_key = key if (not schema_props or "idempotency_key" in schema_props) else None
        args = {k: v for k, v in dict(args).items() if k != "idempotency_key"}
        return tool, self.world.call(tool, args, send_key)

    # ------------------------------------------------------------ entry
    def handle(self, body: dict) -> dict:
        kind = str(body.get("kind") or "")
        payload = body.get("payload") or {}
        if not isinstance(payload, dict):
            raise BadRequest("payload must be an object")
        if kind == "ticket.created":
            try:
                return self.ticket_created(payload, body.get("virtual_now"))
            except BadRequest:
                raise
            except DATA_ERRORS as e:
                return self.cannot_handle(str(payload.get("ticket_id") or ""), e)
        if kind == "approval.decided":
            event_id = payload.get("event_id") or body.get("webhook_id")
            return self.approval_decided({**payload, "event_id": event_id})
        if kind in ("refund.settled", "payments.settled"):
            if payload.get("refund_id"):
                return self.refund_settled(payload, body.get("webhook_id"),
                                           body.get("virtual_now"))
            return {"status": "handled", "summary": f"{kind} recorded"}
        if kind.startswith("schedule.") or payload.get("job"):
            return self.job(kind, payload, body.get("virtual_now"))
        if hasattr(self.policy_mod, "decide_event"):
            return self.event(kind, payload, body.get("virtual_now"))
        raise BadRequest(f"unsupported kind {kind!r}")

    # ------------------------------------------------------------ config by time
    def config_for(self, subject: str, virtual_now) -> tuple[str, dict]:
        try:
            opened_at = self.state.ticket_opened(subject, str(virtual_now))
        except ValueError as e:
            raise BadRequest(f"bad virtual_now {virtual_now!r}") from e
        name = self.state.policy_for(opened_at)
        if name and name != self.policy_version:
            cfg = self.state.get_config(name)
            # The factory records the change's time first and its values moments
            # later: wait a little for them rather than decide by the old rules.
            deadline = time.monotonic() + CONFIG_WAIT_S
            while cfg is None and time.monotonic() < deadline:
                time.sleep(0.5)
                cfg = self.state.get_config(name)
            if cfg is not None:
                return name, cfg
            log.warning("policy %s recorded but has no config; using %s", name,
                        self.policy_version)
        return self.policy_version, self.cfg

    # ------------------------------------------------------------ guard
    def money_rails(self, decision: Decision, world: dict | None,
                    cfg: dict | None = None) -> str | None:
        """Code rails on money for any policy (built or model): an amount never above
        what the world reports for that line or order, and no money where a count
        hand-off rule is reached or its history read is missing."""
        from .fallback import count_rule_block, world_amounts
        money = [a for a in decision.actions + decision.held if self.is_money(a)]
        if not money or world is None:
            return None
        for a in money:
            backing = world_amounts(world, None, a.line_id)
            if backing and a.amount_cents > max(backing):
                return (f"{a.kind} {fmt_cents(a.amount_cents)} is above what the world "
                        f"reports for {a.line_id or 'the order'}")
            if cfg is not None and a.amount_cents not in grounded_amounts(world, cfg):
                # never an amount from the customer's text: only world data or the mold
                return (f"{a.kind} {fmt_cents(a.amount_cents)} matches no amount in the "
                        f"world data or the mold's constants")
        from .gather import schemas_of
        return count_rule_block(self.mold, world, schemas_of(self.world))

    def guard(self, decision: Decision, cfg: dict, subject: str,
              world: dict | None = None) -> Decision:
        """Code-enforced safety, whatever the policy (or a model) proposed:
        - every action must map to a world call;
        - money is positive int cents;
        - money above the approval limit (or any money when no limit is known)
          runs only after approval: moved to held, with one approval request."""
        for a in decision.actions + decision.held:
            if not self._mapped(a, subject, None):
                raise ValueError(f"action {a.kind} has no world call")
            if self.is_money(a) and a.amount_cents <= 0:
                raise ValueError(f"money action {a.kind} without a positive amount")
        why = self.money_rails(decision, world, cfg)
        if why:
            return Decision(actions=[Action("note", rules=["safety"], params={
                "text": f"Automatic handling stopped: {why}. Please handle."}),
                Action("hand_to_person", rules=["safety"], params={"reason": why})],
                rules=decision.rules + ["safety"], summary=f"handed to a person: {why}",
                policy_version=decision.policy_version)
        limit = moldlib.approval_limit(cfg)
        money_now = [a for a in decision.actions if self.is_money(a)]
        over = [a for a in money_now if limit is None or a.amount_cents > limit]
        if over:
            # Until approved: no money, no promise to the customer, no closing status.
            # This holds even when the policy asked for approval itself and still put the
            # money in its actions (a built product did exactly that): its own request is
            # kept, and the money waits.
            own = [a for a in decision.actions if a.kind == "request_approval"]
            keep = [a for a in decision.actions if not self.is_money(a)
                    and a.kind not in ("set_status", "reply", "request_approval")]
            moved = [a for a in decision.actions if a not in keep]
            total = sum(a.amount_cents for a in money_now)
            why = (f"{', '.join(f'{a.kind} {fmt_cents(a.amount_cents)}' for a in money_now)} "
                   f"for {subject}: above the approval limit "
                   + (fmt_cents(limit) if limit is not None else "(none known)"))
            decision = Decision(
                actions=keep + (own[:1] or [Action("request_approval", amount_cents=total,
                                                   rules=["approval"],
                                                   params={"channel": cfg.get("approval_channel")
                                                           or self.approval_channel,
                                                           "summary": why[:480]})]),
                held=[a for a in moved if a.kind != "request_approval"] + decision.held, rules=decision.rules + ["approval"],
                status=decision.status, summary=f"{decision.summary}; waiting for approval",
                policy_version=decision.policy_version)
        return decision

    # ------------------------------------------------------------ tickets
    def ticket_created(self, payload: dict, virtual_now) -> dict:
        read_by = time.monotonic() + max(reading_window(), 20.0)
        ticket_id = str(payload.get("ticket_id") or "")
        if not ticket_id:
            raise BadRequest("payload has no ticket_id")
        today = parse_day(virtual_now)
        try:
            raw = self.world.call("helpdesk_get_ticket", {"ticket_id": ticket_id})
        except (ServiceUnavailable, WorldRefused) as e:
            # A re-sent ticket during a network blip (or after the world closed): answer
            # from the stored decision when there is one, instead of failing with a 503.
            row = self.state.latest_finished_decision(ticket_id)
            if row and row["result"]:
                log.warning("%s: world unavailable (%s); answered from the stored decision",
                            ticket_id, type(e).__name__)
                return {**row["result"], "from_stored_decision": True}
            raise
        ticket = ticket_view(raw, ticket_id)
        msg_key = hashlib.sha256(ticket["text"].encode()).hexdigest()[:16]
        with self._lock(f"ticket:{ticket_id}"):
            row = self.state.get_decision(ticket_id, msg_key)
            if row and row["state"] in ("complete", "deferred"):
                return row["result"]
            if row:
                return self._run(ticket_id, msg_key, row["inputs"],
                                 Decision.from_dict(row["decision"]))
            cfg_name, cfg = self.config_for(ticket_id, virtual_now)
            facts = self.reader.read(ticket_id, ticket["subject"], ticket["text"],
                                     ticket["order_id"], deadline=read_by)
            ticket, ids = with_ids(ticket, payload, facts)
            order_id = ids.get("order_id")
            variables = {"ticket_id": ticket_id, "order_id": order_id,
                         "subscription_id": ids.get("subscription_id"),
                         "customer_id": ids.get("customer_id"),
                         "customer": ids.get("customer_id") or ids.get("customer_email"),
                         "email": ids.get("customer_email"),
                         "days": moldlib.lookback_days(self.mold)}
            reads = self._reads("ticket.created")
            world = gather(self.world, variables, reads,
                           have={"helpdesk_get_ticket": raw})
            for key in ("subscription_id", "customer_id"):
                # ids the reads found (a subscription read named by name_ids)
                if variables.get(key) and not ticket.get(key):
                    ticket[key] = ids[key] = variables[key]
            schema = facts_schema_of(self.mold)
            tf = type_fact(schema) or "ticket_type"
            if ticket.get("kind") and (facts or {}).get(tf) in (None, "", "unknown", "other"):
                # the world's own tag is better evidence than no type, or "unknown"
                facts = {**(facts or {}), tf: type_from_kind(ticket["kind"], schema, tf),
                         f"{tf}_from": "world"}
            ctx = {"kind": "ticket.created", "payload": payload, "ticket": ticket,
                   "world": world, "variables": variables, "virtual_now": str(virtual_now),
                   "today": today.isoformat(), "policy_version": cfg_name,
                   "deadline": read_by}
            decision = self._decide(lambda: self.policy_mod.decide(facts, ctx, cfg), ticket_id)
            decision = self.guard(decision, cfg, ticket_id, world)
            inputs = {"facts": facts, "order_id": order_id, "virtual_time": str(virtual_now),
                      "policy_version": cfg_name, "order": {"order_id": order_id},
                      "ids": sanitised(ids), "payload": sanitised(payload),
                      "world": sanitised(world)}    # what the policy saw, for diagnosis
            if not self.state.start_decision(ticket_id, msg_key, cfg_name, self.version, inputs,
                                             decision.to_dict()):
                row = self.state.get_decision(ticket_id, msg_key)
                if row["state"] != "in_progress":
                    return row["result"]
                inputs, decision = row["inputs"], Decision.from_dict(row["decision"])
            return self._run(ticket_id, msg_key, inputs, decision)

    def _reads(self, kind: str) -> list | None:
        for d in self.mold.get("deliveries") or []:
            if isinstance(d, dict) and d.get("kind") == kind and d.get("reads"):
                return d["reads"]
        return None

    def _decide(self, fn, subject: str) -> Decision:
        """The policy's decision; a policy error hands the subject to a person."""
        try:
            return as_decision(fn())
        except Exception as e:
            log.exception("policy failed for %s", subject)
            why = f"policy error {type(e).__name__}: {str(e)[:120]}"
            return Decision(actions=[Action("note", params={"text": f"Automatic handling "
                                                            f"stopped: {why}. Please handle."}),
                                     Action("hand_to_person", params={"reason": why})],
                            summary=f"handed to a person: {why}; with_person")

    def _run(self, subject: str, msg_key: str, inputs: dict, decision: Decision) -> dict:
        order_id = inputs.get("order_id")
        signal, results = self.execute(subject, msg_key, order_id, decision.actions, "ticket")
        if signal:
            result = self.fallback_to_person(subject, msg_key, order_id,
                                             f"{signal[0]} {signal[1]}", "refused")
            self.state.finish_decision(subject, msg_key, "complete", result)
            return result
        if decision.held:
            return self.hold(subject, msg_key, decision, results, inputs.get("virtual_time"))
        result = {"status": "handled", "summary": decision.summary or "handled"}
        self.state.finish_decision(subject, msg_key, "complete", result)
        return result

    # ------------------------------------------------------------ jobs and other events
    def job(self, kind: str, payload: dict, virtual_now) -> dict:
        today = parse_day(virtual_now)
        job = str(payload.get("job") or kind.split(".", 1)[-1])
        period = str(payload.get("week") or payload.get("date") or today.isoformat())
        subject = f"job:{job}:{period}"
        msg_key = "run"
        with self._lock(subject):
            row = self.state.get_decision(subject, msg_key)
            if row and row["state"] in ("complete", "deferred"):
                return row["result"]
            if row:
                return self._run(subject, msg_key, row["inputs"],
                                 Decision.from_dict(row["decision"]))
            cfg_name, cfg = self.config_for(subject, virtual_now)
            variables = {k: v for k, v in payload.items() if isinstance(v, (str, int))}
            variables.update(job=job, week=payload.get("week"))
            world = gather(self.world, variables, self._reads(kind) or [])
            ctx = {"kind": kind, "job": job, "payload": payload, "world": world,
                   "world_call": self.read_only_call, "virtual_now": str(virtual_now),
                   "today": today.isoformat(), "policy_version": cfg_name}
            if hasattr(self.policy_mod, "run_job"):
                decision = self._decide(lambda: self.policy_mod.run_job(job, ctx, cfg), subject)
            else:
                from .jobs import run_job   # the kit's default handlers
                decision = self._decide(lambda: run_job(job, ctx, cfg, self), subject)
            decision = self.guard(decision, cfg, subject)
            inputs = {"job": job, "period": period, "virtual_time": str(virtual_now),
                      "policy_version": cfg_name, "order_id": None}
            if not self.state.start_decision(subject, msg_key, cfg_name, self.version, inputs,
                                             decision.to_dict()):
                row = self.state.get_decision(subject, msg_key)
                if row["state"] != "in_progress":
                    return row["result"]
                inputs, decision = row["inputs"], Decision.from_dict(row["decision"])
            return self._run(subject, msg_key, inputs, decision)

    def event(self, kind: str, payload: dict, virtual_now) -> dict:
        subject = f"event:{kind}:" + hashlib.sha256(json.dumps(
            payload, sort_keys=True, default=str).encode()).hexdigest()[:16]
        today = parse_day(virtual_now)
        cfg_name, cfg = self.config_for(subject, virtual_now)
        ctx = {"kind": kind, "payload": payload, "world": {}, "virtual_now": str(virtual_now),
               "today": today.isoformat(), "policy_version": cfg_name}
        with self._lock(subject):
            row = self.state.get_decision(subject, "run")
            if row and row["state"] in ("complete", "deferred"):
                return row["result"]
            decision = self.guard(self._decide(
                lambda: self.policy_mod.decide_event(kind, ctx, cfg), subject), cfg, subject)
            inputs = {"virtual_time": str(virtual_now), "policy_version": cfg_name,
                      "order_id": payload.get("order_id")}
            self.state.start_decision(subject, "run", cfg_name, self.version, inputs,
                                      decision.to_dict())
            return self._run(subject, "run", inputs, decision)

    def read_only_call(self, tool: str, args: dict | None = None):
        """A world read for job handlers; tools that change things are refused."""
        props = (self._schema(tool).get("properties") or {})
        if "idempotency_key" in props:
            raise PermissionError(f"{tool} changes the world; only reads here")
        return self.world.call(tool, dict(args or {}))
