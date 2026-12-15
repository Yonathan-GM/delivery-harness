"""Factory contract v1: describe, submit_order, order_status, deliver."""
import asyncio
import hashlib
import json
import logging
import re
import time
from collections import defaultdict
from typing import Awaitable, Callable

from .config import settings
from .router import NoLiveVersion, Router
from .store import Store

log = logging.getLogger("frontdoor")

# Called in the background for each new order; the factory (discovery, build,
# deploy) plugs in here. Signature: async fn(order: dict, product_id: str).
OrderHandler = Callable[[dict, str], Awaitable[None]]


def make_product_id(order: dict) -> str:
    if order.get("kind") == "change" and order.get("product_id"):
        return order["product_id"]
    slug = re.sub(r"[^a-z0-9]+", "-", (order.get("client_name") or "product").lower()).strip("-")
    digest = hashlib.sha256(order["order_id"].encode()).hexdigest()[:6]
    return f"{slug[:30]}-{digest}"


class Tools:
    def __init__(self, store: Store, router: Router, on_order: OrderHandler | None = None,
                 harnesses: list[str] | None = None, models: list[str] | None = None,
                 on_accept: OrderHandler | None = None):
        self.store, self.router, self.on_order = store, router, on_order
        # Optional quick step awaited before submit_order answers (e.g. recording
        # when a change order takes effect, so no delivery after the answer can
        # miss it). Must be fast: submit_order answers within 10 s.
        self.on_accept = on_accept
        self.harnesses = harnesses or ["claude-code"]
        self.models = models or []
        self._delivery_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._background: set[asyncio.Task] = set()

    # ------------------------------------------------------------------
    async def describe(self, _args: dict) -> dict:
        return {
            "contract_version": "1",
            "name": settings.harness_name,
            "version": settings.harness_version,
            "repo_url": settings.repo_url,
            "harnesses": self.harnesses,
            "models": self.models,
        }

    async def submit_order(self, args: dict) -> dict:
        for key in ("order_id", "kind"):
            if not args.get(key):
                raise ValueError(f"missing {key}")
        if args["kind"] not in ("new_product", "change"):
            raise ValueError("kind must be new_product or change")
        if args["kind"] == "change" and not args.get("product_id"):
            raise ValueError("change orders need product_id")
        product_id = make_product_id(args)
        row, created = self.store.insert_order_if_new(args, product_id)
        if created and self.on_accept:
            try:
                await self.on_accept(args, product_id)
            except Exception:  # the background run reports the failure properly
                log.exception("on_accept for order %s failed", args["order_id"])
        if created and self.on_order:
            task = asyncio.create_task(self._run_order(args, product_id))
            self._background.add(task)
            task.add_done_callback(self._background.discard)
        return {
            "accepted": True,
            "product_id": row["product_id"],
            "message": "order accepted" if created else "order already received",
        }

    async def _run_order(self, order: dict, product_id: str) -> None:
        try:
            await self.on_order(order, product_id)
        except Exception as e:  # never let a build crash the front door
            log.exception("order %s failed", order["order_id"])
            self.store.update_order(order["order_id"], state="failed", stage="error",
                                    note=str(e)[:500])

    async def order_status(self, args: dict) -> dict:
        row = self.store.get_order(args.get("order_id", ""))
        if not row:
            raise ValueError("unknown order_id")
        return {
            "state": row["state"],
            "stage": row["stage"] or "",
            "note": row["note"] or "",
            "release": json.loads(row["release"]) if row["release"] else None,
        }

    async def deliver(self, args: dict) -> dict:
        for key in ("product_id", "request_id"):
            if not args.get(key):
                raise ValueError(f"missing {key}")
        rid = args["request_id"]
        received_at = time.time()
        # One lock per request_id: a repeat that arrives while the first is
        # still running waits for it and then gets the same answer.
        async with self._delivery_locks[rid]:
            existing = self.store.get_delivery(rid)
            if existing:
                self.store.mark_repeat(rid)
                return json.loads(existing["result"])
            try:
                timeout = max(5.0, settings.deliver_deadline - 5.0)
                version, app_result = await self.router.forward(args["product_id"], args, timeout)
            except NoLiveVersion:
                # Not stored: a retry after the app is live may still succeed.
                return {"request_id": rid, "status": "rejected", "served_by_version": None,
                        "summary": "no live version for this product"}
            except Exception as e:
                log.exception("deliver %s failed", rid)
                # Not stored either: the app uses idempotency keys on every
                # world call, so Sim Hours' one retry cannot repeat a side effect.
                return {"request_id": rid, "status": "rejected", "served_by_version": None,
                        "summary": f"app error: {type(e).__name__}"}
            status = app_result.get("status")
            if status not in ("handled", "deferred", "rejected"):
                status = "rejected"
            result = {
                "request_id": rid,
                "status": status,
                "served_by_version": version,
                "summary": str(app_result.get("summary", ""))[:1000],
            }
            self.store.save_delivery(args, result, received_at)
            return result


TOOL_SPECS = [
    {
        "name": "describe",
        "description": "Describe this harness (Factory contract v1).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "submit_order",
        "description": "Accept a new_product or change order and work on it in the background.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"}, "run_id": {"type": "string"},
                "kind": {"type": "string", "enum": ["new_product", "change"]},
                "product_id": {"type": "string"}, "client_name": {"type": "string"},
                "request_text": {"type": "string"}, "world": {"type": "object"},
                "virtual_now": {"type": "string"}, "model_gateway": {"type": "object"},
            },
            "required": ["order_id", "kind"],
        },
    },
    {
        "name": "order_status",
        "description": "State of an order: queued, discovering, building, testing, deploying, live or failed.",
        "inputSchema": {"type": "object", "properties": {"order_id": {"type": "string"}},
                        "required": ["order_id"]},
    },
    {
        "name": "deliver",
        "description": "Pass one live request to the product's live version. Same request_id twice returns the first result.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "product_id": {"type": "string"}, "request_id": {"type": "string"},
                "kind": {"type": "string"}, "virtual_now": {"type": "string"},
                "payload": {},
            },
            "required": ["product_id", "request_id"],
        },
    },
]
