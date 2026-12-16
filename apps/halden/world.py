"""The world's services behind one interface.

- World: the methods the desk uses (help desk, payments, team chat), with our own
  canonical argument names. Amounts are int cents.
- HttpWorld: calls the scenario's MCP server (JSON-RPC over HTTP) with the app
  token. The world's tool and argument names live in ONE place, OPS below: each
  operation lists the MCP tool names it may have (the guide's short form or
  "<service>_<operation>") and each argument the field names it may go by;
  ArgAdapter picks the ones the world's own tools/list declares (and coerces
  each value to the declared type). Anything that does not fit is logged as
  "WORLD SCHEMA MISMATCH". Results are read by tolerant adapters (to_ticket,
  to_order, count_returns). Halden Trail is world 2.0.0 (docs/simhours-factory-guide.md).
- world_url_ok(): the world is called only on an https:// mcp_url (the contract
  check sends a synthetic one).
- RetryingWorld: wraps any World and retries ServiceUnavailable (e.g. the help
  desk's 503) with exponential backoff. Safe because every call that changes
  something carries an idempotency key.
- FakeWorld: in-memory world that enforces the brief's behaviour, for tests.
"""
from __future__ import annotations

import copy
import hashlib
import itertools
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Protocol

from .models import KitPart, Line, Order, Ticket

log = logging.getLogger("halden.world")


class ServiceUnavailable(Exception):
    """Temporary: safe to retry with the same idempotency key."""


class WorldRefused(Exception):
    """The world refused the call (e.g. refund above the line's remaining amount)."""


class World(Protocol):
    """Canonical operations (halden-trail 2.0.0, as the World Viewer lists them)."""
    def helpdesk_get_ticket(self, ticket_id: str) -> dict: ...
    def helpdesk_reply(self, ticket_id: str, text: str, idempotency_key: str) -> dict: ...
    def helpdesk_note(self, ticket_id: str, text: str, idempotency_key: str) -> dict: ...
    def helpdesk_set_status(self, ticket_id: str, status: str, idempotency_key: str) -> dict: ...
    def helpdesk_customer_returns(self, customer: str, days: int) -> Any: ...  # customer id
    def payments_get_order(self, order_id: str) -> dict | None: ...
    def payments_find_orders(self, customer: str) -> list[dict]: ...    # customer id or email
    # One line per call, never more than its remaining (exceeds_remaining). The R5
    # shipping refund is a second call on the order's shipping line.
    def payments_refund(self, order_id: str, line_id: str, amount_cents: int,
                        idempotency_key: str, reason: str = "") -> dict: ...
    def payments_credit(self, order_id: str, line_id: str, amount_cents: int, customer: str,
                        idempotency_key: str, reason: str = "") -> dict: ...
    def payments_exchange(self, order_id: str, line_id: str, sku: str,
                          idempotency_key: str) -> dict: ...
    def payments_replacement(self, order_id: str, line_id: str, idempotency_key: str) -> dict: ...
    def payments_label(self, order_id: str, line_id: str, free: bool,
                       idempotency_key: str) -> dict: ...                  # one per line
    def teamchat_request_approval(self, channel: str, subject: str, amount_cents: int,
                                  reason: str, idempotency_key: str) -> dict: ...
    def teamchat_post(self, channel: str, text: str, idempotency_key: str) -> dict: ...
    def teamchat_get_approval(self, approval_id: str) -> dict: ...


class WorldNotAllowed(Exception):
    """The world must not be called (mcp_url is not https://): never retried."""


def world_url_ok(url: str | None) -> bool:
    """Only https:// worlds are called. Tests may allow a local http:// fake with
    HARNESS_ALLOW_HTTP_WORLD=1 (never a remote http:// address)."""
    url = url or ""
    if url.startswith("https://"):
        return True
    local = url.startswith(("http://127.0.0.1", "http://localhost"))
    return local and os.environ.get("HARNESS_ALLOW_HTTP_WORLD") == "1"


# ---------------------------------------------------------------- adapters
def _money(v) -> int:
    """World 2.0.0 amounts are int cents. A float or a string with a decimal
    point ("180.00") is read as dollars, exactly, via Decimal."""
    if isinstance(v, bool):
        raise TypeError("money cannot be a boolean")
    if isinstance(v, int):
        return v
    text = str(v).strip()
    if isinstance(v, float) or "." in text:
        return int((Decimal(text) * 100).quantize(Decimal(1)))
    return int(text)


def _cents(d: dict, *names: str, default: int = 0) -> int:
    """Read money from d under any of `names` (`<name>_cents` or the bare name;
    both are cents in world 2.0.0)."""
    for n in names:
        for k in (f"{n}_cents", n):
            if k in d and d[k] is not None:
                return _money(d[k])
    return default


def _first(d: dict, *names: str, default=None):
    for n in names:
        if n in d and d[n] is not None:
            return d[n]
    return default


def _customer(d: dict) -> tuple[str, str]:
    """(email, customer id) from a ticket or order, however the customer is given."""
    c = d.get("customer")
    email = _first(d, "customer_email", "email", "requester_email", default="")
    cid = _first(d, "customer_id", default="")
    if isinstance(c, dict):
        email = email or _first(c, "email", default="")
        cid = cid or _first(c, "id", "customer_id", default="")
    elif isinstance(c, str):
        email, cid = (email or c, cid) if "@" in c else (email, cid or c)
    return str(email).lower(), str(cid)


def to_ticket(raw: dict, ticket_id: str | None = None) -> Ticket:
    """World 2.0.0 helpdesk_get_ticket: {ticket_id, ticket, text, replies, merged_into}.
    The customer's message is the top-level `text` (routine tickets leave
    ticket.text empty); older shapes (messages list, bare ticket) still work."""
    raw = raw if isinstance(raw, dict) else {}
    inner = raw.get("ticket") if isinstance(raw.get("ticket"), dict) else raw
    texts: list[str] = []
    latest_id = None
    top_text = raw.get("text") if raw is not inner else None
    msgs = inner.get("messages")
    if isinstance(top_text, str) and top_text.strip():
        texts.append(top_text)
        latest_id = _first(raw, "message_id", "latest_message_id")
    elif isinstance(msgs, list) and msgs:
        for m in msgs:
            if isinstance(m, str):
                texts.append(m)
                continue
            author = str(_first(m, "from", "author", "role", default="customer")).lower()
            if author in ("agent", "support", "staff", "assistant", "internal"):
                continue
            texts.append(str(_first(m, "text", "body", "content", default="")))
            latest_id = _first(m, "id", "message_id", default=latest_id)
    else:
        value = _first(inner, "text", "body", "description", "message", default="")
        texts.append(value if isinstance(value, str) else "")
        latest_id = _first(inner, "message_id", "latest_message_id")
    texts = [t for t in texts if isinstance(t, str)]
    if not any(t.strip() for t in texts):
        raise WorldShapeError(f"ticket has no readable message text (ticket fields: "
                              f"{', '.join(sorted(map(str, raw))) or 'none'})")
    email, cid = _customer(inner)
    order_ref = _first(inner, "order_id", "order_number") or _first(raw, "order_id")
    return Ticket(
        ticket_id=str(_first(raw, "ticket_id", default=None) or _first(inner, "ticket_id", "id",
                                                                       default=ticket_id or "")),
        customer_email=email,
        customer_id=cid,
        subject=str(_first(inner, "subject", "title", default="")),
        messages=texts,
        latest_message_id=str(latest_id) if latest_id is not None else None,
        order_ref=str(order_ref) if order_ref else None,
    )


class WorldShapeError(ValueError):
    """The world's answer lacks a field the desk cannot do without (or it does not
    parse). The message names the fields the answer had, never their values."""


def is_shipping_line(ln: dict, line_id: str = "") -> bool:
    """World 2.0.0 puts shipping on its own order line: the line SHIP."""
    kind = str(_first(ln, "type", "kind", "line_type", default="")).lower()
    sku = str(_first(ln, "sku", default="")).upper()
    name = str(_first(ln, "name", "product", "title", default="")).lower()
    lid = str(line_id or _first(ln, "line_id", "id", default="")).upper()
    return (kind == "shipping" or bool(ln.get("is_shipping")) or sku in ("SHIP", "SHIPPING")
            or lid == "SHIP" or name.startswith("shipping"))


def _order_lines(raw: dict) -> list[tuple[str, dict]]:
    """Order lines as (line_id, line): world 2.0.0 gives a dict keyed by line id."""
    lines = raw.get("lines") if raw.get("lines") is not None else raw.get("items")
    if isinstance(lines, dict):
        return [(str(_first(ln, "line_id", "id", default=k)), ln)
                for k, ln in lines.items() if isinstance(ln, dict)]
    if isinstance(lines, list):
        return [(str(_first(ln, "line_id", "id", default=str(i + 1))), ln)
                for i, ln in enumerate(lines) if isinstance(ln, dict)]
    raise WorldShapeError(f"order lines are {type(lines).__name__}, not a list or object "
                          f"(order fields: {', '.join(sorted(map(str, raw))) or 'none'})")


def _date(raw: dict, *names: str) -> date:
    value = _first(raw, *names)
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        raise WorldShapeError(f"order has no readable delivery date (looked for "
                              f"{', '.join(names)}; order fields: "
                              f"{', '.join(field_names(raw)) or 'none'})") from None


def to_order(raw: dict | None) -> Order | None:
    if not raw:
        return None
    if isinstance(raw, dict) and isinstance(raw.get("order"), dict):
        raw = raw["order"]
    if not isinstance(raw, dict):
        raise WorldShapeError(f"order is a {type(raw).__name__}, not an object")
    lines = []
    shipping_fee = _cents(raw, "shipping_fee", "shipping")
    shipping_refunded = _cents(raw, "shipping_refunded")
    shipping_line_id = None
    for line_id, ln in _order_lines(raw):
        paid = _cents(ln, "paid", "price_paid", "price", "amount")
        refunded = _cents(ln, "refunded", "amount_refunded", "already_refunded", default=-1)
        credited = _cents(ln, "credited", "amount_credited", default=0)
        if refunded < 0:  # world 2.0.0 also gives what is left to refund
            remaining = _cents(ln, "remaining", default=-1)
            refunded = paid - remaining - credited if remaining >= 0 else 0
        if is_shipping_line(ln, line_id):
            shipping_line_id, shipping_fee = line_id, paid
            shipping_refunded = refunded + credited
            continue
        parts = [KitPart(name=str(_first(p, "name", "part", default="")),
                         list_price_cents=_cents(p, "list_price", "price"))
                 for p in (ln.get("kit_parts") or ln.get("kit") or ln.get("parts") or [])]
        lines.append(Line(
            line_id=line_id,
            name=str(_first(ln, "name", "product", "title", "sku", default="")),
            price_cents=paid,
            final_sale=bool(_first(ln, "final_sale", "is_final_sale", default=False)),
            refunded_cents=refunded,
            kit_parts=parts,
            credited_cents=credited,
            sku=str(_first(ln, "sku", default=""))))
    delivered_on = _date(raw, "delivered_on", "delivery_date", "delivered_at", "delivered")
    order_id = _first(raw, "order_id", "id", "number")
    if not order_id:
        raise WorldShapeError(f"order has no id (order fields: "
                              f"{', '.join(field_names(raw)) or 'none'})")
    email, cid = _customer(raw)
    return Order(
        order_id=str(order_id),
        customer_email=email,
        customer_id=cid,
        delivered_on=delivered_on,
        lines=lines,
        gift=bool(_first(raw, "gift", "is_gift", default=False)),
        shipping_fee_cents=shipping_fee,
        shipping_refunded_cents=shipping_refunded,
        open_dispute=bool(_first(raw, "dispute_open", "open_dispute", "has_open_dispute",
                                 default=False)),
        shipping_line_id=shipping_line_id,
        world_fields=field_names(raw),
    )


def field_names(raw: dict) -> list[str]:
    """The order's field names, no values: top level, customer.*, lines[].*."""
    names = set(raw)
    if isinstance(raw.get("customer"), dict):
        names |= {f"customer.{k}" for k in raw["customer"]}
    for _, ln in _order_lines(raw):
        names |= {f"lines[].{k}" for k in ln}
    return sorted(str(n) for n in names)


def shape_issues(order: Order) -> list[str]:
    """What the desk cannot do because the world's order did not have the shape we read:
    a shipping fee with no shipping line we can identify, or no customer id."""
    issues = []
    if order.shipping_fee_cents > 0 and not order.shipping_line_id:
        issues.append("the order has a shipping fee but no shipping line we can identify, so "
                      "no R5 shipping refund or credit is sent automatically")
    if not order.customer_id:
        issues.append("no customer id was found on the order or the ticket, so store credit "
                      "(credit_line) cannot be issued and R11 returns are counted by email")
    return issues


RETURN_DATE_FIELDS = ("arrived_at", "arrived_on", "arrival_date", "received_at",
                      "received_on", "returned_at", "returned_on", "date", "created_at")


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def count_returns(raw: Any, today: date | None = None, days: int = 90) -> int | None:
    """helpdesk_customer_returns -> the number of returns in the last `days` days.
    Accepts an int, {"count": n}, a list, or {"returns": [...]}; listed returns that
    carry a date are counted only inside the window (by arrival). None: the shape
    is not one we know, so R11's count cannot be checked (never read as 0)."""
    if _int(raw):
        return raw
    items = None
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        if _int(raw.get("count")):
            return raw["count"]
        if isinstance(raw.get("returns"), list):
            items = raw["returns"]
    if items is None:
        return None
    count = 0
    for item in items:
        when = _first(item, *RETURN_DATE_FIELDS) if isinstance(item, dict) else None
        if today is not None and when is not None:
            try:
                day = date.fromisoformat(str(when)[:10])
            except ValueError:
                day = None           # undated in effect: counted (the safer side)
            if day is not None and (today - day).days > days:
                continue
        count += 1
    return count


def order_list(raw: Any) -> list:
    """payments_find_orders: world 2.0.0 answers {"order_ids": [...]} (ids only);
    older shapes give the orders themselves. Items are order dicts or id strings."""
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for k in ("order_ids", "orders", "results", "items", "ids"):
            if isinstance(raw.get(k), list):
                return raw[k]
    return []


# ---------------------------------------------------------------- retry wrapper
class RetryingWorld:
    """Retries ServiceUnavailable with exponential backoff, for any World."""

    def __init__(self, inner, attempts: int = 5, base_delay: float = 0.2,
                 max_delay: float = 5.0, sleep=time.sleep):
        self._inner, self._attempts = inner, attempts
        self._base, self._max, self._sleep = base_delay, max_delay, sleep

    def __getattr__(self, name):
        fn = getattr(self._inner, name)
        if not callable(fn):
            return fn

        def call(*args, **kwargs):
            for attempt in range(1, self._attempts + 1):
                try:
                    return fn(*args, **kwargs)
                except ServiceUnavailable:
                    if attempt == self._attempts:
                        raise
                    delay = min(self._max, self._base * 2 ** (attempt - 1))
                    log.warning("%s unavailable (attempt %d), retrying in %.1fs", name, attempt, delay)
                    self._sleep(delay)
        return call


# ---------------------------------------------------------------- HTTP (MCP)
class McpClient:
    """Minimal MCP client over Streamable HTTP (JSON or SSE replies): initialize
    once, then tools/call. Shared by the app (HttpWorld) and the factory.
    HTTP 429/5xx and connection errors -> ServiceUnavailable; tool errors ->
    WorldRefused (or ServiceUnavailable when the error says 503/unavailable).
    The token is sent as a Bearer header and never logged."""

    PROTOCOL = "2025-06-18"

    def __init__(self, url: str, token: str, timeout: float = 20.0,
                 client_name: str = "trp2-harness"):
        if not url:
            raise ValueError("MCP url is not set")
        self.url, self.token, self.timeout = url, token, timeout
        self.client_name = client_name
        self._session: str | None = None
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._ready = False

    def _post(self, msg: dict) -> dict | None:
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": self.PROTOCOL,
                   "Authorization": f"Bearer {self.token}"}
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        req = urllib.request.Request(self.url, data=json.dumps(msg).encode(), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                self._session = resp.headers.get("Mcp-Session-Id") or self._session
                body = resp.read().decode()
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            if e.code in (502, 503, 504, 429):
                raise ServiceUnavailable(f"HTTP {e.code}") from e
            raise
        except (urllib.error.URLError, TimeoutError) as e:
            raise ServiceUnavailable(str(e)) from e
        if not body.strip():
            return None
        if "text/event-stream" in ctype:
            data = [ln[5:].strip() for ln in body.splitlines() if ln.startswith("data:")]
            for chunk in reversed(data):
                parsed = json.loads(chunk)
                if "result" in parsed or "error" in parsed:
                    return parsed
            return None
        return json.loads(body)

    def _ensure_ready(self) -> None:
        with self._lock:
            if self._ready:
                return
            self._post({"jsonrpc": "2.0", "id": next(self._ids), "method": "initialize",
                        "params": {"protocolVersion": self.PROTOCOL, "capabilities": {},
                                   "clientInfo": {"name": self.client_name, "version": "1"}}})
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self._ready = True

    def list_tools(self) -> list[dict]:
        """tools/list (every page): each tool's name, inputSchema, ..."""
        self._ensure_ready()
        tools, cursor = [], None
        for _ in range(20):
            params = {"cursor": cursor} if cursor else {}
            resp = self._post({"jsonrpc": "2.0", "id": next(self._ids), "method": "tools/list",
                               "params": params}) or {}
            if "error" in resp:
                raise WorldRefused(f"tools/list: {resp['error']}")
            result = resp.get("result") or {}
            tools += [t for t in result.get("tools", []) if isinstance(t, dict)]
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, tool: str, args: dict) -> Any:
        self._ensure_ready()
        resp = self._post({"jsonrpc": "2.0", "id": next(self._ids), "method": "tools/call",
                           "params": {"name": tool, "arguments": args}}) or {}
        if "error" in resp:
            raise WorldRefused(f"{tool}: {resp['error']}")
        result = resp.get("result") or {}
        data = result.get("structuredContent")
        if data is None:
            texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
            joined = "\n".join(texts)
            try:
                data = json.loads(joined) if joined else {}
            except json.JSONDecodeError:
                data = {"text": joined}
        if result.get("isError"):
            text = json.dumps(data).lower()
            if "503" in text or "unavailable" in text or "try again" in text:
                raise ServiceUnavailable(f"{tool}: {text[:200]}")
            raise WorldRefused(f"{tool}: {text[:300]}")
        return unwrap(tool, data)


def unwrap(tool: str, data: Any) -> Any:
    """Sim Hours wraps every tool answer (docs/world-samples/halden-2.0.0):
    {"ok", "data": {"status", "replayed", "response", "tool"}, "error", "grade"}.
    Returns the response; data.status "error" (e.g. ticket_unknown,
    exceeds_remaining) is a refusal. Unwrapped answers pass through unchanged."""
    if isinstance(data, dict) and "ok" in data and "data" in data:
        if data.get("ok") is False:
            text = json.dumps(data.get("error")).lower()
            if "503" in text or "unavailable" in text or "try again" in text:
                raise ServiceUnavailable(f"{tool}: {text[:200]}")
            raise WorldRefused(f"{tool}: {text[:300]}")
        data = data.get("data")
    if isinstance(data, dict) and "response" in data and "status" in data:
        envelope_status = str(data.get("status")).lower()
        if envelope_status == "error":
            raise_error(tool, data.get("response"))
        data = data.get("response")
        # The envelope's "ok" is the world's explicit success: kept with the answer so a
        # money call can tell a clear success from an ambiguous answer.
        if envelope_status == "ok" and isinstance(data, dict) and "world_status" not in data:
            data = {**data, "world_status": "ok"}
    # Errors also come inside an ordinary answer: {"error": "service_unavailable",
    # "status": 503} (run 01a27de9: TK-122, TK-137). Any answer carrying an error is
    # a failure, never a result.
    if isinstance(data, dict) and data.get("error"):
        raise_error(tool, data)
    return data


def raise_error(tool: str, detail) -> None:
    """service_unavailable / 503 / try again -> ServiceUnavailable (retried with the
    same idempotency key); anything else -> WorldRefused."""
    text = json.dumps(detail, default=str).lower()
    status = detail.get("status") if isinstance(detail, dict) else None
    if (status in (429, 500, 502, 503, 504, "503") or "unavailable" in text
            or "try again" in text or "timeout" in text or "rate_limit" in text):
        raise ServiceUnavailable(f"{tool}: {text[:200]}")
    raise WorldRefused(f"{tool}: {text[:300]}")


# Statuses that mean the world did it (or accepted it: refunds settle later).
SUCCESS_STATUSES = {"ok", "success", "succeeded", "pending", "processing", "completed",
                    "complete", "created", "issued", "settled", "scheduled", "shipped",
                    "accepted", "done"}


def clear_success(result) -> bool:
    """A money call (refund, credit, exchange, replacement, label) counts as done only
    on a clear success: an object with no error, not ok=false, a success status if
    it gives one, and ok=true or an id of what was made (refund_id, label_id...)."""
    if not isinstance(result, dict) or result.get("error") or result.get("ok") is False:
        return False
    status = result.get("status")
    if status is not None and str(status).lower() not in SUCCESS_STATUSES:
        return False
    if result.get("ok") is True or result.get("world_status") == "ok":
        return True
    # An id of something the call made (refund_id, label_id...), not an echo of ours.
    return any(str(k).endswith("_id") and k not in ECHOED_IDS and result.get(k)
               for k in result)


ECHOED_IDS = {"line_id", "order_id", "ticket_id", "customer_id", "persona_id"}



# ---------------------------------------------------------------- tool and argument names
@dataclass(frozen=True)
class Op:
    """One world operation: the MCP tool names it may have (the guide's short form
    first, then "<service>_<operation>"), and for each canonical argument the
    world field names it may go by (the World Viewer's name first)."""
    names: tuple[str, ...]
    args: dict
    mutating: bool = False
    optional: frozenset = frozenset()   # canonical args the desk can do without


# THE one place the world's tool and argument names live (halden-trail 2.0.0, World Viewer).
OPS: dict[str, Op] = {
    "helpdesk_get_ticket": Op(("helpdesk_get_ticket",), {"ticket_id": ("ticket_id", "id")}),
    "helpdesk_reply": Op(("helpdesk_reply",),
                         {"text": ("text", "body", "message"), "ticket_id": ("ticket_id",)}, True),
    "helpdesk_note": Op(("helpdesk_note",),
                        {"text": ("text", "body", "note"), "ticket_id": ("ticket_id",)}, True),
    "helpdesk_set_status": Op(("helpdesk_set_status", "helpdesk_set_ticket_status"),
                              {"status": ("status",), "ticket_id": ("ticket_id",)}, True),
    "helpdesk_customer_returns": Op(("helpdesk_customer_returns",),
                                    {"days": ("days", "window_days"),
                                     "customer": ("customer", "customer_id")}),
    "payments_get_order": Op(("payments_get_order",), {"order_id": ("order_id", "id")}),
    "payments_find_orders": Op(("payments_find_orders",),
                               {"customer": ("query", "customer", "customer_id", "email")}),
    "payments_refund": Op(("payments_refund", "payments_refund_line"),
                          {"amount": ("amount", "amount_cents"), "reason": ("reason",),
                           "line_id": ("line_id",), "order_id": ("order_id",)}, True,
                          frozenset({"reason"})),
    "payments_credit": Op(("payments_credit", "payments_credit_line"),
                          {"amount": ("amount", "amount_cents"), "reason": ("reason",),
                           "line_id": ("line_id",), "customer": ("customer", "customer_id"),
                           "order_id": ("order_id",)}, True, frozenset({"reason"})),
    "payments_exchange": Op(("payments_exchange",),
                            {"sku": ("sku",), "line_id": ("line_id",),
                             "order_id": ("order_id",)}, True),
    "payments_replacement": Op(("payments_replacement",),
                               {"line_id": ("line_id",), "order_id": ("order_id",)}, True),
    "payments_label": Op(("payments_label",),
                         {"free": ("free",), "line_id": ("line_id",),
                          "order_id": ("order_id",)}, True),
    "teamchat_request_approval": Op(("teamchat_request_approval",),
                                    {"amount": ("amount", "amount_cents"),
                                     "reason": ("reason", "summary"), "channel": ("channel",),
                                     "subject": ("subject",)}, True),
    "teamchat_post": Op(("teamchat_post",),
                        {"text": ("text", "message"), "channel": ("channel",)}, True),
    "teamchat_get_approval": Op(("teamchat_get_approval",),
                                {"approval_id": ("approval_id", "id")}),
    "policy_list": Op(("policy_list",), {}),
    "policy_read": Op(("policy_read",), {"page_id": ("page_id", "id")}),
}
TOOL_TO_OP = {name: op for op, spec in OPS.items() for name in spec.names}


def _coerce(value, prop: dict):
    """The value in the type the world's schema declares for the field."""
    kind = prop.get("type") if isinstance(prop, dict) else None
    if kind == "boolean" and not isinstance(value, bool):
        return bool(value)
    if kind == "integer" and isinstance(value, bool):
        return int(value)
    if kind == "string" and not isinstance(value, str):
        return str(value)
    return value


class ArgAdapter:
    """Canonical operation + arguments -> the world's tool name and argument names,
    per its tools/list. Every mismatch is logged once as WORLD SCHEMA MISMATCH."""

    def __init__(self, tools: list[dict] | None = None):
        self.schemas = {t["name"]: (t.get("inputSchema") or {}) for t in tools or []
                        if isinstance(t, dict) and t.get("name")}
        self.known = tools is not None
        self._logged: set[str] = set()

    def _mismatch(self, msg: str) -> str:
        if msg not in self._logged:
            self._logged.add(msg)
            log.warning("WORLD SCHEMA MISMATCH %s", msg)
        return msg

    def tool_name(self, op: str) -> str | None:
        """The name tools/list has for op (None if it has none); the default with no list."""
        names = OPS[op].names
        if not self.known:
            return names[0]
        return next((n for n in names if n in self.schemas), None)

    def build(self, op: str, canonical: dict, idempotency_key: str | None = None
              ) -> tuple[str, dict]:
        spec = OPS[op]
        tool = self.tool_name(op)
        if tool is None:
            self._mismatch(f"{op}: none of {', '.join(spec.names)} is in the world's tools/list")
            tool = spec.names[0]
        schema = self.schemas.get(tool) if self.known else None
        props = (schema or {}).get("properties") or {}
        args: dict = {}
        for name, value in canonical.items():
            if value is None:
                continue
            candidates = spec.args[name]
            if schema is None:
                args[candidates[0]] = value
                continue
            field = next((c for c in candidates if c in props), None)
            if field is None:
                if value in (0, "") and name in spec.optional:
                    continue
                self._mismatch(f"{tool}: no field for {name} (tried {', '.join(candidates)}; "
                               f"world has {', '.join(sorted(props)) or 'none'}); value dropped")
                continue
            args[field] = _coerce(value, props[field])
        if idempotency_key is not None:
            if schema is None or "idempotency_key" in props:
                args["idempotency_key"] = idempotency_key
            else:
                self._mismatch(f"{tool}: no idempotency_key field; sent without one")
        for req in (schema or {}).get("required") or []:
            if req not in args:
                self._mismatch(f"{tool}: world requires {req}, which we do not send")
        return tool, args

    def check(self) -> list[str]:
        """Every mismatch between OPS and this tools/list, for the run log."""
        issues = []
        for op, spec in OPS.items():
            tool = self.tool_name(op)
            if tool is None:
                issues.append(self._mismatch(
                    f"{op}: none of {', '.join(spec.names)} is in the world's tools/list"))
                continue
            schema = self.schemas.get(tool) or {}
            props = schema.get("properties") or {}
            for name, candidates in spec.args.items():
                if not any(c in props for c in candidates) and name not in spec.optional:
                    issues.append(self._mismatch(
                        f"{tool}: no field for {name} (tried {', '.join(candidates)}; "
                        f"world has {', '.join(sorted(props)) or 'none'})"))
            if spec.mutating and "idempotency_key" not in props:
                issues.append(self._mismatch(f"{tool}: no idempotency_key field"))
            covered = {c for cands in spec.args.values() for c in cands} | {"idempotency_key"}
            for req in schema.get("required") or []:
                if req not in covered:
                    issues.append(self._mismatch(f"{tool}: world requires {req}, which we do not send"))
        return issues


class HttpWorld:
    """The desk's World over the scenario's MCP server, with the app token.
    Tool and argument names come from ArgAdapter (OPS + the world's tools/list)."""

    def __init__(self, mcp_url: str, token: str, timeout: float = 20.0):
        if not mcp_url:
            raise ValueError("HALDEN_WORLD_MCP_URL is not set")
        self.allowed = world_url_ok(mcp_url)
        if not self.allowed:
            log.warning("world mcp_url is not https://: no world calls will be made")
        self._mcp = McpClient(mcp_url, token, timeout, client_name="halden-refund-desk")
        self._adapter: ArgAdapter | None = None
        self._adapter_lock = threading.Lock()

    @property
    def adapter(self) -> ArgAdapter:
        with self._adapter_lock:
            if self._adapter is None:
                try:
                    self._adapter = ArgAdapter(self._mcp.list_tools())
                    self._adapter.check()  # logs each mismatch once
                except (ServiceUnavailable, WorldRefused, ValueError, OSError) as e:
                    log.warning("world tools/list failed (%s); using default names",
                                type(e).__name__)
                    return ArgAdapter(None)  # try tools/list again on the next call
            return self._adapter

    def _call(self, op: str, canonical: dict, idempotency_key: str | None = None) -> Any:
        if not self.allowed:
            raise WorldNotAllowed(f"{op}: world mcp_url is not https://")
        tool, args = self.adapter.build(op, canonical, idempotency_key)
        return self._mcp.call_tool(tool, args)

    def helpdesk_get_ticket(self, ticket_id):
        return self._call("helpdesk_get_ticket", {"ticket_id": ticket_id})

    def helpdesk_reply(self, ticket_id, text, idempotency_key):
        return self._call("helpdesk_reply", {"text": text, "ticket_id": ticket_id}, idempotency_key)

    def helpdesk_note(self, ticket_id, text, idempotency_key):
        return self._call("helpdesk_note", {"text": text, "ticket_id": ticket_id}, idempotency_key)

    def helpdesk_set_status(self, ticket_id, status, idempotency_key):
        return self._call("helpdesk_set_status", {"status": status, "ticket_id": ticket_id},
                          idempotency_key)

    def helpdesk_customer_returns(self, customer, days):
        return self._call("helpdesk_customer_returns", {"days": days, "customer": customer})

    def payments_get_order(self, order_id):
        try:
            return self._call("payments_get_order", {"order_id": order_id})
        except WorldRefused:
            return None  # unknown order number

    def payments_find_orders(self, customer, limit: int = 10):
        """The customer's orders; ids (world 2.0.0) are fetched one by one."""
        out = []
        for item in order_list(self._call("payments_find_orders", {"customer": customer}))[:limit]:
            if isinstance(item, dict):
                out.append(item)
            elif isinstance(item, (str, int)) and str(item):
                order = self.payments_get_order(str(item))
                if order:
                    out.append(order)
        return out

    def payments_refund(self, order_id, line_id, amount_cents, idempotency_key, reason=""):
        return self._call("payments_refund", {"amount": amount_cents, "reason": reason,
                                              "line_id": line_id, "order_id": order_id},
                          idempotency_key)

    def payments_credit(self, order_id, line_id, amount_cents, customer, idempotency_key,
                        reason=""):
        return self._call("payments_credit", {"amount": amount_cents, "reason": reason,
                                              "line_id": line_id, "customer": customer,
                                              "order_id": order_id}, idempotency_key)

    def payments_exchange(self, order_id, line_id, sku, idempotency_key):
        return self._call("payments_exchange", {"sku": sku, "line_id": line_id,
                                                "order_id": order_id}, idempotency_key)

    def payments_replacement(self, order_id, line_id, idempotency_key):
        return self._call("payments_replacement", {"line_id": line_id, "order_id": order_id},
                          idempotency_key)

    def payments_label(self, order_id, line_id, free, idempotency_key):
        return self._call("payments_label", {"free": free, "line_id": line_id,
                                             "order_id": order_id}, idempotency_key)

    def teamchat_request_approval(self, channel, subject, amount_cents, reason, idempotency_key):
        return self._call("teamchat_request_approval", {
            "amount": amount_cents, "reason": reason, "channel": channel, "subject": subject},
            idempotency_key)

    def teamchat_post(self, channel, text, idempotency_key):
        return self._call("teamchat_post", {"text": text, "channel": channel}, idempotency_key)

    def teamchat_get_approval(self, approval_id):
        return self._call("teamchat_get_approval", {"approval_id": approval_id})

    def policy_list(self):
        return self._call("policy_list", {})

    def policy_read(self, page_id):
        return self._call("policy_read", {"page_id": page_id})


def from_world_args(tool: str, args: dict) -> tuple[str, dict]:
    """The reverse of ArgAdapter.build, for fakes that serve a FakeWorld over MCP:
    (world tool name, world arguments) -> (canonical operation, its keyword arguments)."""
    op = TOOL_TO_OP[tool]
    kw: dict = {}
    for name, candidates in OPS[op].args.items():
        for c in candidates:
            if c in args:
                kw[name] = args[c]
                break
    kw = {{"amount": "amount_cents"}.get(k, k): v for k, v in kw.items()}
    if "idempotency_key" in args:
        kw["idempotency_key"] = args["idempotency_key"]
    return op, kw


# ---------------------------------------------------------------- fake
def _prop(kind: str) -> dict:
    return {"type": kind}


_K = {"idempotency_key": "string"}
# halden-trail 2.0.0 as its World Viewer lists it, for the fakes only. The tool names
# use "<service>_<operation>" where it differs from the guide's short form, so tests
# exercise ArgAdapter's choice; the real names come from tools/list at run time.
FAKE_TOOL_SCHEMAS = {
    "helpdesk_get_ticket": (["ticket_id"], {"ticket_id": "string"}),
    "helpdesk_reply": (["text", "ticket_id", "idempotency_key"],
                       {"text": "string", "ticket_id": "string", **_K}),
    "helpdesk_note": (["text", "ticket_id", "idempotency_key"],
                      {"text": "string", "ticket_id": "string", **_K}),
    "helpdesk_set_ticket_status": (["status", "ticket_id", "idempotency_key"],
                                   {"status": "string", "ticket_id": "string", **_K}),
    "helpdesk_customer_returns": (["days", "customer"], {"days": "integer", "customer": "string"}),
    "payments_get_order": (["order_id"], {"order_id": "string"}),
    "payments_find_orders": (["query"], {"query": "string"}),
    "payments_refund_line": (["amount", "reason", "line_id", "order_id", "idempotency_key"],
                             {"amount": "integer", "reason": "string", "line_id": "string",
                              "order_id": "string", **_K}),
    "payments_credit_line": (["amount", "reason", "line_id", "customer", "order_id",
                              "idempotency_key"],
                             {"amount": "integer", "reason": "string", "line_id": "string",
                              "customer": "string", "order_id": "string", **_K}),
    "payments_exchange": (["sku", "line_id", "order_id", "idempotency_key"],
                          {"sku": "string", "line_id": "string", "order_id": "string", **_K}),
    "payments_replacement": (["line_id", "order_id", "idempotency_key"],
                             {"line_id": "string", "order_id": "string", **_K}),
    "payments_label": (["free", "line_id", "order_id", "idempotency_key"],
                       {"free": "boolean", "line_id": "string", "order_id": "string", **_K}),
    "teamchat_request_approval": (["amount", "reason", "channel", "subject", "idempotency_key"],
                                  {"amount": "integer", "reason": "string", "channel": "string",
                                   "subject": "string", **_K}),
    "teamchat_post": (["text", "channel", "idempotency_key"],
                      {"text": "string", "channel": "string", **_K}),
    "teamchat_get_approval": (["approval_id"], {"approval_id": "string"}),
    "policy_list": ([], {}),
    "policy_read": (["page_id"], {"page_id": "string"}),
}


def fake_tools_list() -> list[dict]:
    return [{"name": name, "inputSchema": {"type": "object", "required": req,
                                           "properties": {k: _prop(v) for k, v in props.items()}}}
            for name, (req, props) in FAKE_TOOL_SCHEMAS.items()]


def customer_id_for(email: str) -> str:
    """The fake world's customer id for an email (deterministic)."""
    return "cus_" + hashlib.sha256(email.lower().encode()).hexdigest()[:8]


CHANNELS = {"refund-approvals", "refunds", "finance", "accounts", "approvals"}
STATUSES = ("open", "waiting_on_customer", "with_person", "solved")
LEGACY_ORDER_KEYS = {"open_dispute": "dispute_open"}
LEGACY_LINE_KEYS = {"price_paid_cents": "paid", "refunded_cents": "refunded"}


class FakeWorld:
    """In-memory halden-trail 2.0.0 for tests (amounts in cents):
    - helpdesk_get_ticket -> {ticket_id, ticket, text, replies, merged_into}, the
      customer's message in the top-level text (ticket.text left empty);
    - payments_get_order: lines with paid, list_price, final_sale, kit_parts,
      refunded, credited, remaining, sku; shipping is a separate line (type
      "shipping"); gift and dispute_open flags; a customer id;
    - payments_refund (refund_line): one line, `exceeds_remaining` if too much;
    - payments_credit (credit_line): needs the order's customer id;
    - payments_exchange needs a sku; payments_label is one per line;
    - helpdesk_customer_returns(customer id, days);
    - channels without '#' ("#refund-approvals" is channel_unknown);
    - approvals stay pending until decide(); teamchat_get_approval reports them;
    - idempotency keys dedupe (a repeat returns the first result, acts once);
    - payments_replacement reports out_of_stock per `stock`;
    - injected 503s (fail_next) before or after the effect is applied, and
      hard failures (crash_next) that are not retried.
    """

    def __init__(self):
        self.tickets: dict[str, dict] = {}
        self.orders: dict[str, dict] = {}
        self.stock: dict[str, int] = {}          # line_id -> units; missing = in stock
        self.returns: dict[str, int] = {}        # customer id (or email) -> recent returns
        self.statuses: dict[str, str] = {}
        self.approvals: dict[str, dict] = {}     # approval_id -> {status, amount, channel, ...}
        self.labels: dict[tuple[str, str], str] = {}  # (order, line) -> idempotency key
        self.effects: list[tuple[str, dict]] = []   # every applied change, in order
        self.calls: list[str] = []                  # every call attempt, by tool
        self._keys: dict[tuple[str, str], Any] = {}
        self._fail: dict[str, list[bool]] = {}      # tool -> [after_apply, ...]
        self._crash: dict[str, int] = {}
        self._approvals = itertools.count(1)
        self._lock = threading.RLock()
        self.slow_tickets: dict[str, float] = {}   # ticket_id -> seconds get_ticket takes

    # -- seeding / fault injection
    def add_ticket(self, ticket_id: str, email: str, text: str, subject: str = "",
                   order_id: str | None = None) -> None:
        self.tickets[ticket_id] = {
            "ticket_id": ticket_id,
            "ticket": {"ticket_id": ticket_id, "customer": customer_id_for(email),
                       "customer_email": email, "subject": subject, "order_id": order_id,
                       "text": "", "status": "open"},
            "messages": [text], "replies": [], "merged_into": None}

    def add_message(self, ticket_id: str, text: str) -> None:
        self.tickets[ticket_id]["messages"].append(text)

    def add_order(self, order: dict) -> None:
        """Orders in world 2.0.0 shape. Older fixtures (*_cents names, a
        shipping_fee(_cents) field) are converted: the fee becomes a shipping line."""
        o = {LEGACY_ORDER_KEYS.get(k, k): copy.deepcopy(v) for k, v in order.items()}
        fee = o.pop("shipping_fee_cents", None)
        fee = o.pop("shipping_fee", fee) or 0
        o.setdefault("customer_id", customer_id_for(o.get("customer_email", "")))
        for ln in o.get("lines", []):
            for old, new in LEGACY_LINE_KEYS.items():
                if old in ln:
                    ln[new] = ln.pop(old)
            ln.setdefault("refunded", 0)
            ln.setdefault("credited", 0)
            ln["remaining"] = ln["paid"] - ln["refunded"] - ln["credited"]
            ln.setdefault("list_price", ln["paid"])
            ln.setdefault("sku", f"SKU-{ln['line_id']}")
            ln["kit_parts"] = [{"name": p["name"],
                                "list_price": p.get("list_price", p.get("list_price_cents", 0))}
                               for p in ln.get("kit_parts", [])]
        if fee and not any(ln.get("type") == "shipping" for ln in o.get("lines", [])):
            o.setdefault("lines", []).append(
                {"line_id": f"{o['order_id']}-ship", "type": "shipping", "name": "Shipping",
                 "sku": "SHIPPING", "paid": fee, "list_price": fee, "refunded": 0,
                 "credited": 0, "remaining": fee, "final_sale": False, "kit_parts": []})
        self.orders[o["order_id"]] = o

    def decide(self, approval_id: str, decision: str, by: str = "rosa") -> None:
        """A person decides an approval in team chat (what approval.decided reports)."""
        with self._lock:
            self.approvals[approval_id].update(status=decision, decision=decision, by=by)

    def fail_next(self, tool: str, times: int = 1, after_apply: bool = False) -> None:
        self._fail.setdefault(tool, []).extend([after_apply] * times)

    def crash_next(self, tool: str, times: int = 1) -> None:
        self._crash[tool] = self._crash.get(tool, 0) + times

    # -- helpers for assertions
    def of(self, tool: str) -> list[dict]:
        return [args for t, args in self.effects if t == tool]

    def replies(self, ticket_id: str) -> list[str]:
        return [a["text"] for a in self.of("helpdesk_reply") if a["ticket_id"] == ticket_id]

    def money(self, ticket_or_order: str | None = None) -> list[tuple[str, int]]:
        """Money moved, one entry per refund_line / credit_line call."""
        out = []
        for t, a in self.effects:
            if t in ("payments_refund", "payments_credit") and (
                    ticket_or_order is None or a.get("order_id") == ticket_or_order):
                out.append((t.split("_")[1], a["amount_cents"]))
        return out

    # -- plumbing
    def _gate(self, tool: str) -> bool | None:
        """Raise an injected failure that happens before the effect; return
        True if one should happen after it."""
        self.calls.append(tool)
        if self._crash.get(tool):
            self._crash[tool] -= 1
            raise RuntimeError(f"{tool}: injected crash")
        queue = self._fail.get(tool)
        if queue:
            after = queue.pop(0)
            if not after:
                raise ServiceUnavailable(f"{tool}: 503")
            return True
        return None

    def _mutate(self, tool: str, key: str, args: dict, apply) -> Any:
        with self._lock:
            fail_after = self._gate(tool)
            if (tool, key) in self._keys:
                result = self._keys[(tool, key)]
            else:
                result = apply()
                self._keys[(tool, key)] = result
                self.effects.append((tool, {**args, "idempotency_key": key}))
            if fail_after:
                raise ServiceUnavailable(f"{tool}: 503 after apply")
            return copy.deepcopy(result)

    def _line(self, order_id: str, line_id: str) -> dict:
        order = self.orders.get(order_id)
        if not order:
            raise WorldRefused(f"unknown order {order_id}")
        for ln in order["lines"]:
            if ln["line_id"] == line_id:
                return ln
        raise WorldRefused(f"unknown line {line_id}")

    def _matches(self, order: dict, customer: str) -> bool:
        c = str(customer).lower()
        return c in (str(order.get("customer_email", "")).lower(),
                     str(order.get("customer_id", "")).lower())

    # -- help desk
    def helpdesk_get_ticket(self, ticket_id):
        if ticket_id in self.slow_tickets:   # outside the lock: only this call is slow
            time.sleep(self.slow_tickets[ticket_id])
        with self._lock:
            self._gate("helpdesk_get_ticket")
            if ticket_id not in self.tickets:
                raise WorldRefused(f"unknown ticket {ticket_id}")
            t = copy.deepcopy(self.tickets[ticket_id])
            return {"ticket_id": t["ticket_id"], "ticket": t["ticket"],
                    "text": "\n\n".join(t["messages"]), "replies": t["replies"],
                    "merged_into": t["merged_into"]}

    def helpdesk_reply(self, ticket_id, text, idempotency_key):
        return self._mutate("helpdesk_reply", idempotency_key,
                            {"ticket_id": ticket_id, "text": text}, lambda: {"ok": True})

    def helpdesk_note(self, ticket_id, text, idempotency_key):
        return self._mutate("helpdesk_note", idempotency_key,
                            {"ticket_id": ticket_id, "text": text}, lambda: {"ok": True})

    def helpdesk_set_status(self, ticket_id, status, idempotency_key):
        if status not in STATUSES:
            raise WorldRefused(f"bad status {status}")

        def apply():
            self.statuses[ticket_id] = status
            return {"ok": True}
        return self._mutate("helpdesk_set_status", idempotency_key,
                            {"ticket_id": ticket_id, "status": status}, apply)

    def helpdesk_customer_returns(self, customer, days):
        with self._lock:
            self._gate("helpdesk_customer_returns")
            emails = {o.get("customer_email", "").lower() for o in self.orders.values()
                      if o.get("customer_id") == customer}
            count = self.returns.get(customer, 0) or max(
                [self.returns.get(e, 0) for e in emails] or [0])
            return {"customer": customer, "days": days, "count": count}

    # -- payments
    def payments_get_order(self, order_id):
        with self._lock:
            self._gate("payments_get_order")
            o = self.orders.get(order_id)
            return copy.deepcopy(o) if o else None

    def payments_find_orders(self, customer):
        with self._lock:
            self._gate("payments_find_orders")
            return [copy.deepcopy(o) for o in self.orders.values() if self._matches(o, customer)]

    def payments_refund(self, order_id, line_id, amount_cents, idempotency_key, reason=""):
        if not isinstance(amount_cents, int) or amount_cents <= 0:
            raise WorldRefused("amount must be positive int cents")

        def apply():
            ln = self._line(order_id, line_id)
            if amount_cents > ln["remaining"]:
                raise WorldRefused("exceeds_remaining")
            ln["refunded"] += amount_cents
            ln["remaining"] -= amount_cents
            return {"refund_id": f"rf-{len(self.of('payments_refund')) + 1}", "ok": True,
                    "status": "pending"}
        return self._mutate("payments_refund", idempotency_key,
                            {"order_id": order_id, "line_id": line_id,
                             "amount_cents": amount_cents, "reason": reason}, apply)

    def payments_credit(self, order_id, line_id, amount_cents, customer, idempotency_key,
                        reason=""):
        if not isinstance(amount_cents, int) or amount_cents <= 0:
            raise WorldRefused("amount must be positive int cents")

        def apply():
            if not customer:   # any customer id: a gift's credit goes to the recipient
                raise WorldRefused("customer_required: credit_line needs a customer id")
            ln = self._line(order_id, line_id)
            if amount_cents > ln["remaining"]:
                raise WorldRefused("exceeds_remaining")
            ln["credited"] += amount_cents
            ln["remaining"] -= amount_cents
            return {"credit_id": f"cr-{len(self.of('payments_credit')) + 1}"}
        return self._mutate("payments_credit", idempotency_key,
                            {"order_id": order_id, "line_id": line_id, "customer": customer,
                             "amount_cents": amount_cents, "reason": reason}, apply)

    def payments_exchange(self, order_id, line_id, sku, idempotency_key):
        if not sku:
            raise WorldRefused("sku_required")

        def apply():
            self._line(order_id, line_id)
            return {"ok": True, "sku": sku}
        return self._mutate("payments_exchange", idempotency_key,
                            {"order_id": order_id, "line_id": line_id, "sku": sku}, apply)

    def payments_replacement(self, order_id, line_id, idempotency_key):
        def apply():
            if self.stock.get(line_id, 1) <= 0:
                return {"ok": False, "out_of_stock": True}
            self.stock[line_id] = self.stock.get(line_id, 1) - 1
            return {"ok": True, "out_of_stock": False}
        with self._lock:
            result = self._mutate("payments_replacement", idempotency_key,
                                  {"order_id": order_id, "line_id": line_id}, apply)
            if result.get("out_of_stock"):  # nothing shipped: not an effect
                self.effects = [e for e in self.effects
                                if e[1].get("idempotency_key") != idempotency_key]
            return result

    def payments_label(self, order_id, line_id, free, idempotency_key):
        def apply():
            self._line(order_id, line_id)
            if (order_id, line_id) in self.labels:
                raise WorldRefused("label_exists: one label per line")
            self.labels[(order_id, line_id)] = idempotency_key
            return {"label_id": f"lb-{line_id}", "ok": True}
        return self._mutate("payments_label", idempotency_key,
                            {"order_id": order_id, "line_id": line_id, "free": free}, apply)

    # -- team chat
    def _channel(self, channel):
        if channel not in CHANNELS:
            raise WorldRefused(f"channel_unknown: {channel}")

    def teamchat_request_approval(self, channel, subject, amount_cents, reason, idempotency_key):
        self._channel(channel)

        def apply():
            aid = f"ap-{next(self._approvals)}"
            self.approvals[aid] = {"approval_id": aid, "status": "pending", "channel": channel,
                                   "amount": amount_cents, "subject": subject, "reason": reason}
            return {"approval_id": aid}
        return self._mutate("teamchat_request_approval", idempotency_key,
                            {"channel": channel, "subject": subject,
                             "amount_cents": amount_cents, "reason": reason}, apply)

    def teamchat_post(self, channel, text, idempotency_key):
        self._channel(channel)
        return self._mutate("teamchat_post", idempotency_key,
                            {"channel": channel, "text": text}, lambda: {"ok": True})

    def teamchat_get_approval(self, approval_id):
        with self._lock:
            self._gate("teamchat_get_approval")
            if approval_id not in self.approvals:
                raise WorldRefused(f"unknown approval {approval_id}")
            return copy.deepcopy(self.approvals[approval_id])
