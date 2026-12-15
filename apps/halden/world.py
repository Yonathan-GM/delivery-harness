"""The world's services behind one interface.

- World: the methods the desk uses (help desk, payments, team chat).
- HttpWorld: calls the scenario's MCP server (JSON-RPC over HTTP) with the app
  token. Tool names follow the brief; the exact argument and result shapes are
  unknown until the scenario opens, so every call goes through one `_call` and
  results are read by tolerant adapters (to_ticket, to_order, count_returns).
- RetryingWorld: wraps any World and retries ServiceUnavailable (e.g. the help
  desk's 503) with exponential backoff. Safe because every call that changes
  something carries an idempotency key.
- FakeWorld: in-memory world that enforces the brief's behaviour, for tests.
"""
from __future__ import annotations

import copy
import itertools
import json
import logging
import threading
import time
import urllib.error
import urllib.request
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
    def helpdesk_get_ticket(self, ticket_id: str) -> dict: ...
    def helpdesk_reply(self, ticket_id: str, text: str, idempotency_key: str) -> dict: ...
    def helpdesk_note(self, ticket_id: str, text: str, idempotency_key: str) -> dict: ...
    def helpdesk_set_status(self, ticket_id: str, status: str, idempotency_key: str) -> dict: ...
    def helpdesk_customer_returns(self, email: str, days: int) -> Any: ...
    def payments_get_order(self, order_id: str) -> dict | None: ...
    def payments_find_orders(self, email: str) -> list[dict]: ...
    def payments_refund(self, order_id: str, line_id: str, amount_cents: int,
                        idempotency_key: str, shipping_cents: int = 0, reason: str = "") -> dict: ...
    def payments_credit(self, order_id: str, line_id: str | None, amount_cents: int,
                        idempotency_key: str, reason: str = "") -> dict: ...
    def payments_exchange(self, order_id: str, line_id: str, idempotency_key: str) -> dict: ...
    def payments_replacement(self, order_id: str, line_id: str, idempotency_key: str) -> dict: ...
    def payments_label(self, order_id: str, ticket_id: str, free: bool, fee_cents: int,
                       idempotency_key: str) -> dict: ...
    def teamchat_request_approval(self, channel: str, ticket_id: str, amount_cents: int,
                                  summary: str, idempotency_key: str) -> dict: ...
    def teamchat_post(self, channel: str, text: str, idempotency_key: str) -> dict: ...


# ---------------------------------------------------------------- adapters
def _cents(d: dict, *names: str, default: int = 0) -> int:
    """Read money from d under any of `names`; `<name>_cents` is cents, a bare
    name is dollars (int, float or string) converted exactly via Decimal."""
    for n in names:
        if f"{n}_cents" in d and d[f"{n}_cents"] is not None:
            return int(d[f"{n}_cents"])
        if n in d and d[n] is not None:
            return int((Decimal(str(d[n])) * 100).quantize(Decimal(1)))
    return default


def _first(d: dict, *names: str, default=None):
    for n in names:
        if n in d and d[n] is not None:
            return d[n]
    return default


def to_ticket(raw: dict, ticket_id: str | None = None) -> Ticket:
    raw = raw.get("ticket", raw) if isinstance(raw, dict) else {}
    msgs = raw.get("messages")
    texts: list[str] = []
    latest_id = None
    if isinstance(msgs, list) and msgs:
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
        texts.append(str(_first(raw, "text", "body", "description", "message", default="")))
        latest_id = _first(raw, "message_id", "latest_message_id")
    customer = raw.get("customer") if isinstance(raw.get("customer"), dict) else {}
    return Ticket(
        ticket_id=str(_first(raw, "ticket_id", "id", default=ticket_id or "")),
        customer_email=str(_first(raw, "customer_email", "email", "requester_email",
                                  default=customer.get("email", ""))).lower(),
        subject=str(_first(raw, "subject", "title", default="")),
        messages=texts,
        latest_message_id=str(latest_id) if latest_id is not None else None,
        order_ref=(str(_first(raw, "order_id", "order_number")) if _first(raw, "order_id", "order_number")
                   else None),
    )


def to_order(raw: dict | None) -> Order | None:
    if not raw:
        return None
    raw = raw.get("order", raw)
    lines = []
    for i, ln in enumerate(raw.get("lines") or raw.get("items") or []):
        parts = [KitPart(name=str(_first(p, "name", "part", default="")),
                         list_price_cents=_cents(p, "list_price", "price"))
                 for p in (ln.get("kit_parts") or ln.get("parts") or [])]
        lines.append(Line(
            line_id=str(_first(ln, "line_id", "id", default=str(i + 1))),
            name=str(_first(ln, "name", "product", "title", "sku", default="")),
            price_cents=_cents(ln, "price_paid", "paid", "price", "amount"),
            final_sale=bool(_first(ln, "final_sale", "is_final_sale", default=False)),
            refunded_cents=_cents(ln, "refunded", "amount_refunded", "already_refunded"),
            kit_parts=parts))
    delivered = str(_first(raw, "delivered_on", "delivery_date", "delivered_at", "delivered"))
    return Order(
        order_id=str(_first(raw, "order_id", "id", "number")),
        customer_email=str(_first(raw, "customer_email", "email", default="")).lower(),
        delivered_on=date.fromisoformat(delivered[:10]),
        lines=lines,
        gift=bool(_first(raw, "gift", "is_gift", default=False)),
        shipping_fee_cents=_cents(raw, "shipping_fee", "shipping"),
        shipping_refunded_cents=_cents(raw, "shipping_refunded"),
        open_dispute=bool(_first(raw, "open_dispute", "dispute_open", "has_open_dispute",
                                 default=False)),
    )


def count_returns(raw: Any) -> int:
    if isinstance(raw, int):
        return raw
    if isinstance(raw, list):
        return len(raw)
    if isinstance(raw, dict):
        if "count" in raw:
            return int(raw["count"])
        for k in ("returns", "items", "results"):
            if isinstance(raw.get(k), list):
                return len(raw[k])
    return 0


def order_list(raw: Any) -> list[dict]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for k in ("orders", "results", "items"):
            if isinstance(raw.get(k), list):
                return raw[k]
    return []


# ---------------------------------------------------------------- refunds
def send_refund(world, order_id: str, line_id: str, item_cents: int, shipping_cents: int,
                idempotency_key: str, reason: str = "") -> dict:
    """The one place that decides how an item refund plus an R5 shipping refund
    reach payments_refund.

    For now: one call for item + shipping, with shipping_cents naming the
    shipping part. TO CONFIRM when the scenario opens: if payments_refund takes
    shipping as a separate call, send the shipping part as its own refund here
    with the key f"{idempotency_key}:shipping" (still deterministic).
    """
    if not isinstance(item_cents, int) or not isinstance(shipping_cents, int):
        raise TypeError("refund amounts must be int cents")
    return world.payments_refund(order_id, line_id, item_cents + shipping_cents,
                                 idempotency_key, shipping_cents=shipping_cents, reason=reason)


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
        return data



class HttpWorld:
    """The desk's World over the scenario's MCP server, with the app token."""

    def __init__(self, mcp_url: str, token: str, timeout: float = 20.0):
        if not mcp_url:
            raise ValueError("HALDEN_WORLD_MCP_URL is not set")
        self._mcp = McpClient(mcp_url, token, timeout, client_name="halden-refund-desk")

    def _call(self, tool: str, args: dict) -> Any:
        return self._mcp.call_tool(tool, args)

    # Each method maps to one tool. Argument names follow the brief; adjust
    # here only, once the scenario's tool schemas are visible via `view`.
    def helpdesk_get_ticket(self, ticket_id):
        return self._call("helpdesk_get_ticket", {"ticket_id": ticket_id})

    def helpdesk_reply(self, ticket_id, text, idempotency_key):
        return self._call("helpdesk_reply", {"ticket_id": ticket_id, "text": text,
                                             "idempotency_key": idempotency_key})

    def helpdesk_note(self, ticket_id, text, idempotency_key):
        return self._call("helpdesk_note", {"ticket_id": ticket_id, "text": text,
                                            "idempotency_key": idempotency_key})

    def helpdesk_set_status(self, ticket_id, status, idempotency_key):
        return self._call("helpdesk_set_status", {"ticket_id": ticket_id, "status": status,
                                                  "idempotency_key": idempotency_key})

    def helpdesk_customer_returns(self, email, days):
        return self._call("helpdesk_customer_returns", {"email": email, "days": days})

    def payments_get_order(self, order_id):
        try:
            return self._call("payments_get_order", {"order_id": order_id})
        except WorldRefused:
            return None  # unknown order number

    def payments_find_orders(self, email):
        return order_list(self._call("payments_find_orders", {"email": email}))

    def payments_refund(self, order_id, line_id, amount_cents, idempotency_key,
                        shipping_cents=0, reason=""):
        return self._call("payments_refund", {
            "order_id": order_id, "line_id": line_id, "amount_cents": amount_cents,
            "shipping_cents": shipping_cents, "reason": reason, "idempotency_key": idempotency_key})

    def payments_credit(self, order_id, line_id, amount_cents, idempotency_key, reason=""):
        return self._call("payments_credit", {
            "order_id": order_id, "line_id": line_id, "amount_cents": amount_cents,
            "reason": reason, "idempotency_key": idempotency_key})

    def payments_exchange(self, order_id, line_id, idempotency_key):
        return self._call("payments_exchange", {"order_id": order_id, "line_id": line_id,
                                                "idempotency_key": idempotency_key})

    def payments_replacement(self, order_id, line_id, idempotency_key):
        return self._call("payments_replacement", {"order_id": order_id, "line_id": line_id,
                                                   "idempotency_key": idempotency_key})

    def payments_label(self, order_id, ticket_id, free, fee_cents, idempotency_key):
        return self._call("payments_label", {"order_id": order_id, "ticket_id": ticket_id,
                                             "free": free, "fee_cents": fee_cents,
                                             "idempotency_key": idempotency_key})

    def teamchat_request_approval(self, channel, ticket_id, amount_cents, summary,
                                  idempotency_key):
        return self._call("teamchat_request_approval", {
            "channel": channel, "ticket_id": ticket_id, "amount_cents": amount_cents,
            "summary": summary, "idempotency_key": idempotency_key})

    def teamchat_post(self, channel, text, idempotency_key):
        return self._call("teamchat_post", {"channel": channel, "text": text,
                                            "idempotency_key": idempotency_key})


# ---------------------------------------------------------------- fake
class FakeWorld:
    """In-memory world for tests. Enforces:
    - idempotency keys dedupe (a repeat returns the first result, acts once);
    - payments_refund refuses more than the line's remaining paid amount
      (plus the order's unrefunded shipping fee, sent as shipping_cents);
    - payments_replacement reports out_of_stock per `stock`;
    - injected 503s (fail_next) before or after the effect is applied, and
      hard failures (crash_next) that are not retried.
    """

    def __init__(self):
        self.tickets: dict[str, dict] = {}
        self.orders: dict[str, dict] = {}
        self.stock: dict[str, int] = {}          # line_id -> units; missing = in stock
        self.returns: dict[str, int] = {}        # email -> returns in the window
        self.statuses: dict[str, str] = {}
        self.effects: list[tuple[str, dict]] = []   # every applied change, in order
        self.calls: list[str] = []                  # every call attempt, by tool
        self._keys: dict[tuple[str, str], Any] = {}
        self._fail: dict[str, list[bool]] = {}      # tool -> [after_apply, ...]
        self._crash: dict[str, int] = {}
        self._approvals = itertools.count(1)
        self._lock = threading.RLock()
        self.slow_tickets: dict[str, float] = {}   # ticket_id -> seconds get_ticket takes

    # -- seeding / fault injection
    def add_ticket(self, ticket_id: str, email: str, text: str, subject: str = "") -> None:
        self.tickets[ticket_id] = {"ticket_id": ticket_id, "customer_email": email,
                                   "subject": subject,
                                   "messages": [{"id": f"{ticket_id}-m1", "from": "customer",
                                                 "text": text}]}

    def add_message(self, ticket_id: str, text: str) -> None:
        msgs = self.tickets[ticket_id]["messages"]
        msgs.append({"id": f"{ticket_id}-m{len(msgs) + 1}", "from": "customer", "text": text})

    def add_order(self, order: dict) -> None:
        self.orders[order["order_id"]] = copy.deepcopy(order)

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

    # -- help desk
    def helpdesk_get_ticket(self, ticket_id):
        if ticket_id in self.slow_tickets:   # outside the lock: only this call is slow
            time.sleep(self.slow_tickets[ticket_id])
        with self._lock:
            self._gate("helpdesk_get_ticket")
            if ticket_id not in self.tickets:
                raise WorldRefused(f"unknown ticket {ticket_id}")
            return copy.deepcopy(self.tickets[ticket_id])

    def helpdesk_reply(self, ticket_id, text, idempotency_key):
        return self._mutate("helpdesk_reply", idempotency_key,
                            {"ticket_id": ticket_id, "text": text}, lambda: {"ok": True})

    def helpdesk_note(self, ticket_id, text, idempotency_key):
        return self._mutate("helpdesk_note", idempotency_key,
                            {"ticket_id": ticket_id, "text": text}, lambda: {"ok": True})

    def helpdesk_set_status(self, ticket_id, status, idempotency_key):
        if status not in ("waiting_on_customer", "with_person", "solved"):
            raise WorldRefused(f"bad status {status}")

        def apply():
            self.statuses[ticket_id] = status
            return {"ok": True}
        return self._mutate("helpdesk_set_status", idempotency_key,
                            {"ticket_id": ticket_id, "status": status}, apply)

    def helpdesk_customer_returns(self, email, days):
        with self._lock:
            self._gate("helpdesk_customer_returns")
            return {"count": self.returns.get(email.lower(), 0), "days": days}

    # -- payments
    def payments_get_order(self, order_id):
        with self._lock:
            self._gate("payments_get_order")
            o = self.orders.get(order_id)
            return copy.deepcopy(o) if o else None

    def payments_find_orders(self, email):
        with self._lock:
            self._gate("payments_find_orders")
            return [copy.deepcopy(o) for o in self.orders.values()
                    if o["customer_email"].lower() == email.lower()]

    def payments_refund(self, order_id, line_id, amount_cents, idempotency_key,
                        shipping_cents=0, reason=""):
        if not isinstance(amount_cents, int) or amount_cents <= 0:
            raise WorldRefused("amount must be positive int cents")

        def apply():
            order = self.orders[order_id]
            ln = self._line(order_id, line_id)
            item = amount_cents - shipping_cents
            ship_left = order.get("shipping_fee_cents", 0) - order.get("shipping_refunded_cents", 0)
            if shipping_cents < 0 or shipping_cents > ship_left:
                raise WorldRefused("shipping refund above the unrefunded shipping fee")
            if item > ln["price_paid_cents"] - ln.get("refunded_cents", 0):
                raise WorldRefused("refund above the line's remaining paid amount")
            ln["refunded_cents"] = ln.get("refunded_cents", 0) + item
            order["shipping_refunded_cents"] = order.get("shipping_refunded_cents", 0) + shipping_cents
            return {"refund_id": f"rf-{len(self.of('payments_refund')) + 1}", "ok": True}
        return self._mutate("payments_refund", idempotency_key,
                            {"order_id": order_id, "line_id": line_id,
                             "amount_cents": amount_cents, "shipping_cents": shipping_cents}, apply)

    def payments_credit(self, order_id, line_id, amount_cents, idempotency_key, reason=""):
        if not isinstance(amount_cents, int) or amount_cents <= 0:
            raise WorldRefused("amount must be positive int cents")
        return self._mutate("payments_credit", idempotency_key,
                            {"order_id": order_id, "line_id": line_id,
                             "amount_cents": amount_cents},
                            lambda: {"credit_id": f"cr-{len(self.of('payments_credit')) + 1}"})

    def payments_exchange(self, order_id, line_id, idempotency_key):
        return self._mutate("payments_exchange", idempotency_key,
                            {"order_id": order_id, "line_id": line_id}, lambda: {"ok": True})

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

    def payments_label(self, order_id, ticket_id, free, fee_cents, idempotency_key):
        return self._mutate("payments_label", idempotency_key,
                            {"order_id": order_id, "ticket_id": ticket_id, "free": free,
                             "fee_cents": fee_cents}, lambda: {"label_id": "lb", "ok": True})

    # -- team chat
    def teamchat_request_approval(self, channel, ticket_id, amount_cents, summary,
                                  idempotency_key):
        return self._mutate("teamchat_request_approval", idempotency_key,
                            {"channel": channel, "ticket_id": ticket_id,
                             "amount_cents": amount_cents, "summary": summary},
                            lambda: {"approval_id": f"ap-{next(self._approvals)}"})

    def teamchat_post(self, channel, text, idempotency_key):
        return self._mutate("teamchat_post", idempotency_key,
                            {"channel": channel, "text": text}, lambda: {"ok": True})
