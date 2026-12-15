"""Relay transport: Sim Hours cannot reach us, so we connect out to it.

The front door is an MCP client of SIMHOURS_RELAY_URL (Authorization: Bearer
SIMHOURS_RELAY_KEY) and loops (tool names and fields from docs/relay-tools.json):

  endpoint_inbox_next {wait_s}            long-poll; {"item": null} when nothing came
  endpoint_inbox_ack  {message_id}        we are working on it (else handed out again after 30 s)
  endpoint_reply      {message_id, output | error{code, message}}   before item.deadline
  run_webhook_send    {run_id, webhook_id, type, data, in_reply_to}

Item: {message_id, run_id, kind: call|webhook|probe|health, tool + args (call, health),
type + webhook_id + body (webhook), request (probe), deadline}.

Each item runs in its own task (a slow deliver does not hold up the others) through
the same tool handlers and the same once-per-id store as the HTTP front door, keyed
"relay:<message_id>", so a repeated item gets the stored first reply and no tool runs
twice. Signature rules do not apply here: the relay key authenticates us both ways.
Logs carry kind, tool, message id, outcome and time; never args, bodies or the key.
"""
import asyncio
import json
import logging
import random
import time
import urllib.error
import urllib.request
from datetime import datetime

from .config import settings
from .tools import TOOL_SPECS, WebhookRetryLater

log = logging.getLogger("frontdoor.relay")

PROTOCOL = "2025-06-18"
TOOL_NAMES = {s["name"] for s in TOOL_SPECS}
REPLY_MARGIN_S = 2.0      # stop waiting for the work this long before the deadline, to reply in time
DEFAULT_DEADLINE_S = 60.0  # if an item carries no readable deadline


class RelayError(Exception):
    """The relay could not be reached or refused a call (message never holds the key)."""


# ---- MCP client -----------------------------------------------------------------
class RelayClient:
    """A small MCP (Streamable HTTP) client. Calls block, so they run in threads."""

    def __init__(self, url: str, key: str, timeout: float = 15.0):
        self.url, self._key, self.timeout = url, key, timeout
        self._session: str | None = None
        self._ids = iter(range(1, 1 << 62))

    def __repr__(self) -> str:
        return f"RelayClient({self.url!r})"

    def _post(self, method: str, params: dict | None, timeout: float, notify: bool = False):
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            msg["id"] = next(self._ids)
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream",
                   "Authorization": f"Bearer {self._key}", "MCP-Protocol-Version": PROTOCOL}
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        req = urllib.request.Request(self.url, data=json.dumps(msg).encode(), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                if method == "initialize":
                    self._session = r.headers.get("Mcp-Session-Id")
                ctype, raw = r.headers.get("Content-Type", ""), r.read().decode()
        except urllib.error.HTTPError as e:
            raise RelayError(f"{method}: HTTP {e.code}") from None
        except (urllib.error.URLError, OSError) as e:
            raise RelayError(f"{method}: {type(e).__name__}") from None
        if notify or not raw.strip():
            return None
        if "event-stream" in ctype:  # take the last data: line of the stream
            data = [ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")]
            raw = data[-1] if data else "null"
        try:
            reply = json.loads(raw)
        except json.JSONDecodeError:
            raise RelayError(f"{method}: reply is not JSON") from None
        if not isinstance(reply, dict) or "error" in reply:
            err = reply.get("error") if isinstance(reply, dict) else None
            raise RelayError(f"{method}: {err.get('message') if isinstance(err, dict) else 'bad reply'}")
        return reply.get("result")

    async def rpc(self, method: str, params: dict | None = None, timeout: float | None = None,
                  notify: bool = False):
        return await asyncio.to_thread(self._post, method, params, timeout or self.timeout, notify)

    async def connect(self) -> dict:
        self._session = None
        info = await self.rpc("initialize", {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": settings.harness_name, "version": settings.harness_version}})
        await self.rpc("notifications/initialized", notify=True)
        return info or {}

    async def list_tools(self) -> list[dict]:
        return (await self.rpc("tools/list") or {}).get("tools", [])

    async def call(self, name: str, args: dict, timeout: float | None = None) -> dict:
        result = await self.rpc("tools/call", {"name": name, "arguments": args}, timeout) or {}
        data = result.get("structuredContent")
        if data is None:  # fall back to the text copy
            try:
                data = json.loads(result["content"][0]["text"])
            except (KeyError, IndexError, TypeError, json.JSONDecodeError):
                data = {}
        if result.get("isError"):
            code = data.get("code") or data.get("error") if isinstance(data, dict) else None
            raise RelayError(f"{name}: tool error {code or ''}".rstrip())
        return data if isinstance(data, dict) else {}

    async def inbox_next(self, wait_s: float) -> dict | None:
        out = await self.call("endpoint_inbox_next", {"wait_s": wait_s}, timeout=wait_s + 15)
        return out.get("item")

    async def ack(self, message_id: str) -> None:
        await self.call("endpoint_inbox_ack", {"message_id": message_id})

    async def reply(self, message_id: str, *, output: dict | None = None,
                    error: dict | None = None) -> str:
        args: dict = {"message_id": message_id}
        if error is not None:
            args["error"] = error
        else:
            args["output"] = output if isinstance(output, dict) else {}
        return str((await self.call("endpoint_reply", args)).get("status", ""))

    async def send_run_webhook(self, run_id: str, webhook_id: str, type_: str,
                               data: dict | None = None, in_reply_to: str | None = None) -> dict:
        args: dict = {"run_id": run_id, "webhook_id": webhook_id, "type": type_, "data": data or {}}
        if in_reply_to:
            args["in_reply_to"] = in_reply_to
        return await self.call("run_webhook_send", args)


# ---- deadlines ---------------------------------------------------------------------
def parse_deadline(value, now: float | None = None) -> float:
    """Item deadline as unix seconds: ISO-8601 text, or a number in seconds or ms."""
    now = time.time() if now is None else now
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value / 1000.0 if value > 1e11 else float(value)
    if isinstance(value, str) and value:
        try:
            return float(value) / 1000.0 if float(value) > 1e11 else float(value)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                return dt.timestamp()
        except ValueError:
            pass
    log.warning("item has no readable deadline; using %ss", DEFAULT_DEADLINE_S)
    return now + DEFAULT_DEADLINE_S


# ---- the loop ----------------------------------------------------------------------
class Relay:
    def __init__(self, client: RelayClient, app, *, wait_s: float = 20.0,
                 max_in_flight: int = 32, backoff_s: tuple[float, float] = (1.0, 30.0)):
        self.client, self.wait_s = client, wait_s
        self.tools, self.once = app.state.tools, app.state.once
        self.answer_rpc, self.health = app.state.answer, app.state.health
        self.backoff_min, self.backoff_max = backoff_s
        self._slots = asyncio.Semaphore(max_in_flight)
        self._tasks: set[asyncio.Future] = set()  # item handlers and their shielded work
        self.connects = 0  # for tests and /health-style checks

    async def run(self) -> None:
        backoff = self.backoff_min
        try:
            while True:
                try:
                    await self.client.connect()
                    self.connects += 1
                    log.info("relay connected (%s)", self.client.url)
                    while True:
                        await self._slots.acquire()  # at most max_in_flight items at once
                        try:
                            item = await self.client.inbox_next(self.wait_s)
                        except BaseException:
                            self._slots.release()
                            raise
                        backoff = self.backoff_min
                        if not item:
                            self._slots.release()
                            continue
                        task = asyncio.create_task(self._handle_and_release(item))
                        self._tasks.add(task)
                        task.add_done_callback(self._tasks.discard)
                except RelayError as e:
                    delay = backoff * (1 + random.random() / 2)
                    log.warning("relay error (%s); reconnecting in %.1fs", e, delay)
                    await asyncio.sleep(delay)
                    backoff = min(backoff * 2, self.backoff_max)
        finally:  # shutting down: stop the work in flight (repeats will redo unsaved work)
            pending = list(self._tasks)
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def _handle_and_release(self, item: dict) -> None:
        try:
            await self.handle(item)
        except Exception:
            log.exception("relay item %s crashed", item.get("message_id"))
        finally:
            self._slots.release()

    async def handle(self, item: dict) -> None:
        started = time.monotonic()
        mid, kind = str(item.get("message_id") or ""), item.get("kind")
        tool = item.get("tool") if kind in ("call", "health") else None
        deadline = parse_deadline(item.get("deadline"))
        if not mid:
            log.warning("relay item without message_id ignored (kind=%s)", kind)
            return
        if deadline <= time.time():
            self._log(kind, tool, mid, "expired_on_arrival", "-", started)
            return
        try:
            await self.client.ack(mid)
        except RelayError as e:
            log.warning("relay ack %s failed (%s); working on it anyway", mid, e)

        unstored: dict = {}

        async def produce():
            reply = await self._work(item, kind, tool)
            if reply.get("error", {}).get("code") == "temporarily_unavailable":
                unstored["reply"] = reply  # not stored: a redelivery runs it again
                return None
            return 200, "application/json", json.dumps(reply).encode()

        # The work is shielded: if the deadline comes first we reply with an error but
        # let it finish, so its result is stored for a repeat of the same message.
        work = asyncio.ensure_future(self.once.run(f"relay:{mid}", produce))
        self._tasks.add(work)
        work.add_done_callback(self._tasks.discard)
        budget = deadline - time.time() - REPLY_MARGIN_S
        try:
            answer, repeated = await asyncio.wait_for(asyncio.shield(work), max(0.0, budget))
            reply = json.loads(answer[2]) if answer else unstored["reply"]
            outcome = ("repeat:" if repeated else "") + ("error" if "error" in reply else "output")
        except asyncio.TimeoutError:
            reply = {"error": {"code": "deadline_exceeded",
                               "message": "work did not finish before the deadline"}}
            outcome = "deadline_exceeded"
        status = await self._reply(mid, reply, deadline)
        self._log(kind, tool, mid, outcome, status, started)

    async def _work(self, item: dict, kind, tool) -> dict:
        """The reply for one item: {"output": {...}} or {"error": {"code", "message"}}."""
        if kind in ("call", "health"):
            if tool not in TOOL_NAMES:
                if kind == "health":
                    return {"output": {"ok": True}}
                return {"error": {"code": "unknown_tool", "message": f"unknown tool {tool}"[:500]}}
            args = item.get("args") if isinstance(item.get("args"), dict) else {}
            try:
                return {"output": await getattr(self.tools, tool)(args)}
            except ValueError as e:
                return {"error": {"code": "invalid_params", "message": str(e)[:500]}}
            except Exception as e:
                log.exception("relay tool %s crashed", tool)
                return {"error": {"code": "internal_error", "message": type(e).__name__}}
        if kind == "webhook":
            # World webhook {"type", "timestamp", "data"}: to the run's live app.
            body = item.get("body")
            if isinstance(body, str):
                try:
                    body = json.loads(body)
                except json.JSONDecodeError:
                    body = None
            envelope = dict(body) if isinstance(body, dict) else {}
            envelope.setdefault("type", item.get("type"))
            webhook_id = str(item.get("webhook_id") or item.get("message_id"))
            try:
                await self.tools.world_webhook(item.get("run_id"), webhook_id, envelope)
            except WebhookRetryLater:
                return {"error": {"code": "temporarily_unavailable",
                                  "message": "product not reachable; send again"}}
            except ValueError as e:
                return {"error": {"code": "invalid_params", "message": str(e)[:500]}}
            return {"output": {}}
        if kind == "probe":
            return {"output": await self._probe(item.get("request"))}
        return {"error": {"code": "unknown_kind", "message": f"unknown kind {kind}"[:500]}}

    async def _probe(self, request) -> dict:
        """A probe is an HTTP request Sim Hours would have sent us: answer it as the
        HTTP front door would (minus the signature check), as {status, body}."""
        request = request if isinstance(request, dict) else {}
        method = str(request.get("method") or "GET").upper()
        path = str(request.get("path") or request.get("url") or "/").split("?")[0]
        if path.rstrip("/").endswith("/health"):
            response = await self.health(None)
        elif path.rstrip("/").endswith("/mcp") and method == "POST":
            body = request.get("body")
            raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            response = await self.answer_rpc(raw)
        else:
            log.info("relay probe for an unknown route (method=%s, keys=%s)",
                     method, sorted(request)[:10])
            return {"status": 404, "body": json.dumps({"error": "not found"})}
        return {"status": response.status_code, "body": bytes(response.body).decode()}

    async def _reply(self, mid: str, reply: dict, deadline: float) -> str:
        delay = 0.25
        while True:
            try:
                return await self.client.reply(mid, output=reply.get("output"),
                                               error=reply.get("error"))
            except RelayError as e:
                if time.time() + delay >= deadline:
                    log.warning("relay reply %s failed (%s); deadline reached", mid, e)
                    return "failed"
                await asyncio.sleep(delay)
                delay = min(delay * 2, 2.0)

    @staticmethod
    def _log(kind, tool, mid, outcome, status, started) -> None:
        log.info("relay item kind=%s tool=%s id=%s outcome=%s reply=%s ms=%d",
                 kind, tool or "-", mid, outcome, status, (time.monotonic() - started) * 1000)


# ---- python -m frontdoor.relay: print and save the relay's tool schemas -------------
def _main() -> None:
    import os
    import sys

    from .__main__ import _load_dotenv

    _load_dotenv()
    key = os.environ.get("SIMHOURS_RELAY_KEY", "")
    url = os.environ.get("SIMHOURS_RELAY_URL") or "https://simhours.10academy.org/api/mcp/relay"
    if not key:
        sys.exit("SIMHOURS_RELAY_KEY is not set")

    async def go():
        client = RelayClient(url, key)
        info = await client.connect()
        return info, await client.list_tools()

    info, tools = asyncio.run(go())
    for t in tools:
        print(f"== {t['name']}\n{t.get('description', '')}")
        print("inputSchema:", json.dumps(t.get("inputSchema")))
        print("outputSchema:", json.dumps(t.get("outputSchema")), "\n")
    out = sys.argv[1] if len(sys.argv) > 1 else "docs/relay-tools.json"
    with open(out, "w") as f:
        json.dump({"source": "tools/list on SIMHOURS_RELAY_URL",
                   "server": info.get("serverInfo"), "instructions": info.get("instructions"),
                   "tools": tools}, f, indent=2)
        f.write("\n")
    print(f"saved {out}")


if __name__ == "__main__":
    _main()
