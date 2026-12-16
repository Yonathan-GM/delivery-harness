"""The stub product: answers every deliver (any kind, schedule.* jobs included)
with status "handled" and a short summary naming the kind.

It never moves money and never calls a world service: it has no world client
at all (the deployer gives it no world URL or token). Payloads are not read
beyond the kind, and nothing from them is logged.
"""
from __future__ import annotations

import logging
import os

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

log = logging.getLogger("stub")
KIND_MAX = 80


def answer(body, version: str) -> dict:
    body = body if isinstance(body, dict) else {}
    kind = body.get("kind")
    kind = str(kind)[:KIND_MAX] if isinstance(kind, str) and kind else "unknown"
    rid = body.get("request_id")
    return {"request_id": rid if isinstance(rid, str) else "", "status": "handled",
            "summary": f"stub product {version}: {kind} received; no action taken",
            "version": version}


def create_app(version: str | None = None) -> Starlette:
    version = version or os.environ.get("APP_VERSION") or os.environ.get("HALDEN_VERSION",
                                                                         "1.0.0")

    async def deliver(request: Request):
        try:
            body = await request.json()
        except ValueError:
            body = {}
        out = answer(body, version)
        log.info("delivery %s -> handled (%s)", out["request_id"], out["summary"])
        return JSONResponse(out)

    async def health(_):
        return JSONResponse({"ok": True, "version": version, "product": "stub"})

    return Starlette(routes=[Route("/deliver", deliver, methods=["POST"]),
                             Route("/health", health)])
