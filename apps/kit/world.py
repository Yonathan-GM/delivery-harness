"""The world, for any product: MCP client, answer unwrapping, retries, tool names.

- McpClient: MCP over Streamable HTTP (JSON or SSE), shared by apps and the factory.
- unwrap / raise_error: Sim Hours wraps answers ({"ok","data":{"status","response"}});
  errors also come in-band ({"error": ..., "status": 503}). 503-like -> ServiceUnavailable
  (retried with the same idempotency key), anything else -> WorldRefused.
- clear_success: a money call counts as done only on a clear success.
- RetryingWorld: retries ServiceUnavailable with backoff, for any world object.
- Op / ArgAdapter: canonical operation + arguments -> the world's tool and field
  names, per its tools/list. A product passes its own ops table; ops_from_tools()
  builds one straight from tools/list (each tool is its own op, each field its own
  argument), so a client we have never seen works without a hand-written table.
- McpWorld: call(op, canonical, idempotency_key) over an McpClient + ArgAdapter.
- world_url_ok(): only https:// worlds are called (the contract check sends a
  synthetic URL); HARNESS_ALLOW_HTTP_WORLD=1 allows a local http fake in tests.
"""
from __future__ import annotations

import itertools
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

log = logging.getLogger("kit.world")

class ServiceUnavailable(Exception):
    """Temporary: safe to retry with the same idempotency key."""


class WorldRefused(Exception):
    """The world refused the call (e.g. refund above the line's remaining amount)."""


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
def money(v) -> int:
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


def cents(d: dict, *names: str, default: int = 0) -> int:
    """Read money from d under any of `names` (`<name>_cents` or the bare name;
    both are cents in world 2.0.0)."""
    for n in names:
        for k in (f"{n}_cents", n):
            if k in d and d[k] is not None:
                return money(d[k])
    return default


def first(d: dict, *names: str, default=None):
    for n in names:
        if n in d and d[n] is not None:
            return d[n]
    return default

class WorldShapeError(ValueError):
    """The world's answer lacks a field the desk cannot do without (or it does not
    parse). The message names the fields the answer had, never their values."""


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

    def __init__(self, tools: list[dict] | None = None, ops: dict[str, Op] | None = None):
        self.ops = ops if ops is not None else ops_from_tools(tools or [])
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
        names = self.ops[op].names
        if not self.known:
            return names[0]
        return next((n for n in names if n in self.schemas), None)

    def build(self, op: str, canonical: dict, idempotency_key: str | None = None
              ) -> tuple[str, dict]:
        spec = self.ops[op]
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
            candidates = spec.args.get(name, (name,))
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
        for op, spec in self.ops.items():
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


def ops_from_tools(tools: list[dict]) -> dict[str, Op]:
    """An ops table read from tools/list: each tool is an op of the same name and
    each of its fields an argument of the same name. Mutating = it takes an
    idempotency_key. For clients we have no hand-written table for."""
    ops: dict[str, Op] = {}
    for t in tools or []:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        schema = t.get("inputSchema") or {}
        props = schema.get("properties") or {}
        required = set(schema.get("required") or [])
        args = {k: (k,) for k in props if k != "idempotency_key"}
        ops[t["name"]] = Op((t["name"],), args, "idempotency_key" in props,
                            frozenset(k for k in args if k not in required))
    return ops


class McpWorld:
    """A world over MCP with one token: call(op, canonical args, idempotency_key).
    Tool and field names come from ArgAdapter (the given ops table, or one built
    from tools/list). Unknown canonical args for an op are passed through as-is."""

    def __init__(self, mcp_url: str, token: str, timeout: float = 20.0,
                 ops: dict[str, Op] | None = None, client_name: str = "kit-desk"):
        if not mcp_url:
            raise ValueError("world mcp_url is not set")
        self.allowed = world_url_ok(mcp_url)
        if not self.allowed:
            log.warning("world mcp_url is not https://: no world calls will be made")
        self._mcp = McpClient(mcp_url, token, timeout, client_name=client_name)
        self._ops = ops
        self._adapter: ArgAdapter | None = None
        self._adapter_lock = threading.Lock()

    def make_adapter(self, tools: list[dict] | None) -> "ArgAdapter":
        return ArgAdapter(tools, self._ops)

    @property
    def adapter(self) -> "ArgAdapter":
        with self._adapter_lock:
            if self._adapter is None:
                try:
                    self._adapter = self.make_adapter(self._mcp.list_tools())
                    self._adapter.check()  # logs each mismatch once
                except (ServiceUnavailable, WorldRefused, ValueError, OSError) as e:
                    log.warning("world tools/list failed (%s); using default names",
                                type(e).__name__)
                    return self.make_adapter(None)  # tools/list again on the next call
            return self._adapter

    def tools(self) -> list[str]:
        """Tool names the world offers this token (empty if tools/list failed)."""
        return sorted(self.adapter.schemas)

    def _call(self, op: str, canonical: dict, idempotency_key: str | None = None) -> Any:
        if not self.allowed:
            raise WorldNotAllowed(f"{op}: world mcp_url is not https://")
        adapter = self.adapter
        if op not in adapter.ops:      # not in tools/list (or the table): send as given
            args = {k: v for k, v in canonical.items() if v is not None}
            if idempotency_key is not None:
                args["idempotency_key"] = idempotency_key
            return self._mcp.call_tool(op, args)
        tool, args = adapter.build(op, canonical, idempotency_key)
        return self._mcp.call_tool(tool, args)

    def call(self, op: str, args: dict | None = None, idempotency_key: str | None = None) -> Any:
        return self._call(op, dict(args or {}), idempotency_key)
