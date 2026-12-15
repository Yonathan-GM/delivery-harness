"""The front door: an MCP server (Streamable HTTP, JSON responses) on POST /mcp.

Written directly on Starlette instead of an SDK so the raw request body is
available for the signature check and every step is visible.
"""
import asyncio
import json
import logging

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import auth
from .config import settings
from .router import Router
from .store import Store
from .tools import TOOL_SPECS, OrderHandler, Tools

log = logging.getLogger("frontdoor")

DEFAULT_PROTOCOL = "2025-06-18"
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602


def _error(id_, code, message):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _tool_result(data: dict, is_error: bool = False) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(data)}],
        "structuredContent": data,
        "isError": is_error,
    }


def create_app(on_order: OrderHandler | None = None, store: Store | None = None,
               router: Router | None = None, on_accept: OrderHandler | None = None,
               secret: str | None = None) -> Starlette:
    secret = settings.secret if secret is None else secret
    store = store or Store(settings.db_path)
    router = router or Router()
    tools = Tools(store, router, on_order, on_accept=on_accept)
    tool_names = {s["name"] for s in TOOL_SPECS}
    # webhook-id -> event set once the first copy of that message has been answered
    in_flight: dict[str, asyncio.Event] = {}

    if not secret:
        log.warning("SIMHOURS_SIGNING_SECRET is not set: running WITHOUT auth (dev mode)")

    async def handle_one(msg: dict) -> dict | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
            return _error(msg.get("id") if isinstance(msg, dict) else None,
                          INVALID_REQUEST, "invalid request")
        method, id_, params = msg["method"], msg.get("id"), msg.get("params") or {}
        if id_ is None:  # notification (e.g. notifications/initialized): no reply
            return None
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": id_, "result": {
                "protocolVersion": params.get("protocolVersion") or DEFAULT_PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": settings.harness_name, "version": settings.harness_version},
            }}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": id_, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": id_, "result": {"tools": TOOL_SPECS}}
        if method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            if name not in tool_names:
                return _error(id_, INVALID_PARAMS, f"unknown tool {name}")
            try:
                data = await getattr(tools, name)(args)
                return {"jsonrpc": "2.0", "id": id_, "result": _tool_result(data)}
            except ValueError as e:
                return {"jsonrpc": "2.0", "id": id_,
                        "result": _tool_result({"error": str(e)}, is_error=True)}
            except Exception as e:
                log.exception("tool %s crashed", name)
                return {"jsonrpc": "2.0", "id": id_,
                        "result": _tool_result({"error": type(e).__name__}, is_error=True)}
        return _error(id_, METHOD_NOT_FOUND, f"unknown method {method}")

    async def mcp(request: Request) -> Response:
        if request.method != "POST":
            return Response(status_code=405, headers={"Allow": "POST"})
        raw = await request.body()
        try:
            auth.verify_request(secret, request.headers, raw, settings.signature_max_age)
        except auth.AuthError as e:
            log.warning("refused call: %s", e)
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        webhook_id = request.headers.get("webhook-id")
        if not webhook_id:
            return await answer(raw)
        # A repeated webhook-id gets the exact first response; the tools do not run again.
        # Copies arriving while the first is still running wait for it.
        while True:
            saved = store.get_webhook_response(webhook_id)
            if saved:
                log.info("repeated webhook-id: returning the stored response")
                return Response(saved["body"], status_code=saved["status"],
                                media_type=saved["media_type"])
            event = in_flight.get(webhook_id)
            if event is None:
                break
            await event.wait()  # first copy done (or crashed: then the loop runs it here)
        event = in_flight[webhook_id] = asyncio.Event()
        try:
            response = await answer(raw)
            store.save_webhook_response(webhook_id, response.status_code,
                                        response.media_type, bytes(response.body))
            return response
        finally:
            del in_flight[webhook_id]
            event.set()

    async def answer(raw: bytes) -> Response:
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            return JSONResponse(_error(None, PARSE_ERROR, "parse error"), status_code=400)
        if isinstance(body, list):
            replies = [r for r in [await handle_one(m) for m in body] if r is not None]
            return JSONResponse(replies) if replies else Response(status_code=202)
        reply = await handle_one(body)
        return JSONResponse(reply) if reply is not None else Response(status_code=202)

    async def health(_request: Request) -> Response:
        return JSONResponse({"ok": True, "routes": router.snapshot()})

    app = Starlette(routes=[
        Route("/mcp", mcp, methods=["GET", "POST", "DELETE"]),
        Route("/health", health),
    ])
    app.state.store, app.state.router, app.state.tools = store, router, tools
    return app
