"""One product version as an HTTP service: POST /deliver and GET /health.

The desk's handle(body) runs in a thread. BadRequest -> "rejected" (final);
WorldNotAllowed -> "rejected"; any other error -> HTTP 503, which the front door
does not store, so Sim Hours' retry comes back and resumes (finished world calls
are skipped by their idempotency keys). After each delivery the approval backup
check runs off the delivery's path.
"""
from __future__ import annotations

import asyncio
import logging
import threading

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .desk import BadRequest
from .world import WorldNotAllowed

log = logging.getLogger("kit.service")


def create_service(desk, version: str, health: dict | None = None) -> Starlette:
    health = dict(health or {})

    async def deliver(request: Request):
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return JSONResponse({"status": "rejected", "summary": "body must be a JSON object"})
        rid = body.get("request_id")
        try:
            result = await asyncio.to_thread(desk.handle, body)
        except BadRequest as e:
            result = {"status": "rejected", "summary": str(e)}
        except WorldNotAllowed:
            result = {"status": "rejected",
                      "summary": "world not called: its mcp_url is not https://"}
        except Exception as e:
            log.exception("delivery %s failed", rid)
            return JSONResponse({"request_id": rid, "status": "rejected",
                                 "summary": f"temporary error: {type(e).__name__}"},
                                status_code=503)
        result = {**result, "summary": str(result.get("summary", ""))[:2000]}
        log.info("delivery %s kind=%s -> %s: %s", rid, body.get("kind"), result["status"],
                 result["summary"])
        if body.get("virtual_now"):  # approval backup, off the delivery's path
            threading.Thread(target=desk.check_stale_approvals, args=(body["virtual_now"],),
                             daemon=True).start()
        return JSONResponse({"request_id": rid, **result, "version": version})

    async def health_route(_):
        return JSONResponse({"ok": True, "version": version, **health})

    app = Starlette(routes=[Route("/deliver", deliver, methods=["POST"]),
                            Route("/health", health_route)])
    app.state.desk = desk
    return app
