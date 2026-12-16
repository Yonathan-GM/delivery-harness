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
from .once import Once
from .router import NoLiveVersion, Router
from .store import ORDER_STATES, Store

log = logging.getLogger("frontdoor")

# Called in the background for each new order; the factory (discovery, build,
# deploy) plugs in here. Signature: async fn(order: dict, product_id: str).
OrderHandler = Callable[[dict, str], Awaitable[None]]


def make_product_id(order: dict) -> str:
    """A change order keeps the product_id it is given. A new product's id is unique
    per run (a short hash of run_id + order_id): Sim Hours reuses order_ids across
    runs, and routes, state DBs, deployments and delivery dedupe hang off this id."""
    if order.get("kind") == "change" and order.get("product_id"):
        return order["product_id"]
    slug = re.sub(r"[^a-z0-9]+", "-", (order.get("client_name") or "product").lower()).strip("-")
    run_id = str(order.get("run_id") or "")
    seed = f"{run_id}\n{order['order_id']}" if run_id else order["order_id"]
    digest = hashlib.sha256(seed.encode()).hexdigest()[:8]
    return f"{slug[:30]}-{digest}"


SUMMARY_MAX = 2000  # guide: summary <= 2,000 chars
DELIVER_STATUSES = ("handled", "deferred", "rejected")


def deliver_output(request_id: str, result: dict) -> dict:
    """deliver's answer in contract shape: four keys, all strings, never null.
    Also applied to stored answers, so a repeat looks exactly like the first."""
    status = result.get("status")
    return {
        "request_id": request_id,
        "status": status if status in DELIVER_STATUSES else "rejected",
        "served_by_version": str(result.get("served_by_version") or ""),
        "summary": str(result.get("summary") or "")[:SUMMARY_MAX],
    }


class WebhookRetryLater(Exception):
    """A world webhook that could not be handled now (no live version, app error):
    nothing is stored, so the world's next attempt is handled afresh."""


WORLD_EVENTS = {"approval.decided", "refund.settled"}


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
        self.once = Once(store)  # first answer per message id (HTTP, relay, world webhooks)
        self._background: set[asyncio.Task] = set()

    # ------------------------------------------------------------------
    async def describe(self, _args: dict) -> dict:
        return {
            "contract_version": "1",
            "name": str(settings.harness_name),
            "version": str(settings.harness_version),
            "repo_url": str(settings.repo_url or ""),
            "harnesses": [str(h) for h in self.harnesses],
            "models": [str(m) for m in self.models],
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
        answer = {"accepted": True, "product_id": product_id, "message": "order accepted"}
        row, created = self.store.insert_order_if_new(args, product_id, answer)
        if created and self.on_accept:
            try:
                await self.on_accept(args, product_id)
            except Exception:  # the background run reports the failure properly
                log.exception("on_accept for order %s failed", args["order_id"])
        if created and self.on_order:
            task = asyncio.create_task(self._run_order(args, product_id))
            self._background.add(task)
            task.add_done_callback(self._background.discard)
        # Every repeat of an order_id gets the first answer, unchanged.
        if row.get("answer"):
            return json.loads(row["answer"])
        return {"accepted": True, "product_id": str(row["product_id"]),
                "message": "order accepted"}  # orders stored before answers were kept

    async def world_webhook(self, run_id: str | None, webhook_id: str, envelope) -> dict:
        """A world webhook ({"type", "timestamp", "data"}) for a run: passed to the
        run's product's live version as a delivery of that kind. Each webhook-id is
        handled once (the first answer is returned to repeats); approval ids are
        deduped again by the app. Raises WebhookRetryLater when it should be retried."""
        if isinstance(envelope, (str, bytes)):
            try:
                envelope = json.loads(envelope)
            except json.JSONDecodeError as e:
                raise ValueError("webhook body is not JSON") from e
        if not isinstance(envelope, dict) or not webhook_id:
            raise ValueError("webhook needs a webhook-id and a JSON object body")
        kind = str(envelope.get("type") or "")

        async def produce():
            order = self.store.order_for_run(run_id) if run_id else None
            if kind not in WORLD_EVENTS or not order:
                log.info("world webhook %s type=%s: %s", webhook_id, kind or "?",
                         "no product for this run" if kind in WORLD_EVENTS else "not used")
                return 200, "application/json", json.dumps({"status": "ignored"}).encode()
            data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
            args = {"product_id": order["product_id"], "request_id": f"webhook:{webhook_id}",
                    "kind": kind, "virtual_now": envelope.get("timestamp"), "payload": data,
                    "webhook_id": webhook_id}
            try:
                version, result = await self.router.forward(
                    order["product_id"], args, max(5.0, settings.deliver_deadline - 5.0))
            except NoLiveVersion:
                return None
            except Exception as e:
                log.warning("world webhook %s to %s failed: %s", webhook_id, order["product_id"],
                            type(e).__name__)
                return None
            out = deliver_output(args["request_id"], {**result, "served_by_version": version})
            log.info("world webhook %s type=%s -> %s on %s", webhook_id, kind, out["status"],
                     version)
            return 200, "application/json", json.dumps(out).encode()

        answer, _repeat = await self.once.run(f"world-webhook:{webhook_id}", produce)
        if answer is None:
            raise WebhookRetryLater(f"webhook {webhook_id} not handled yet")
        return json.loads(answer[2])

    async def _run_order(self, order: dict, product_id: str) -> None:
        try:
            await self.on_order(order, product_id)
        except Exception as e:  # never let a build crash the front door
            log.exception("order %s failed", order["order_id"])
            self.store.update_order(order["order_id"], order.get("run_id"), state="failed",
                                    stage="error", note=str(e)[:500])

    async def order_status(self, args: dict) -> dict:
        # order_status only gets order_id: the latest run that has it answers.
        row = self.store.get_order(args.get("order_id", ""))
        if not row:
            raise ValueError("unknown order_id")
        out = {"state": str(row["state"]), "stage": str(row["stage"] or ""),
               "note": str(row["note"] or "")}
        # The guide: release is the released version as a string ("1.0.0"), omitted
        # until there is one. The full release record stays in the store.
        release = json.loads(row["release"]) if row["release"] else None
        version = release.get("version") if isinstance(release, dict) else release
        if version:
            out["release"] = str(version)
        return out

    async def deliver(self, args: dict) -> dict:
        for key in ("product_id", "request_id"):
            if not args.get(key):
                raise ValueError(f"missing {key}")
        rid = str(args["request_id"])
        pid = str(args["product_id"])
        received_at = time.time()
        # One lock per (product, request_id): a repeat that arrives while the first
        # is still running waits for it and then gets the same answer. Product ids
        # are per run, so the same request_id in another run is another delivery.
        async with self._delivery_locks[(pid, rid)]:
            existing = self.store.get_delivery(pid, rid)
            if existing:
                self.store.mark_repeat(pid, rid)
                return deliver_output(rid, json.loads(existing["result"]))
            try:
                timeout = max(5.0, settings.deliver_deadline - 5.0)
                version, app_result = await self.router.forward(args["product_id"], args, timeout)
            except NoLiveVersion:
                # Not stored: a retry after the app is live may still succeed.
                return deliver_output(rid, {"status": "rejected",
                                            "summary": "no live version for this product"})
            except Exception as e:
                log.exception("deliver %s failed", rid)
                # Not stored either: the app uses idempotency keys on every
                # world call, so Sim Hours' one retry cannot repeat a side effect.
                return deliver_output(rid, {"status": "rejected",
                                            "summary": f"app error: {type(e).__name__}"})
            app_result = app_result if isinstance(app_result, dict) else {}
            result = deliver_output(rid, {**app_result, "served_by_version": version})
            self.store.save_delivery({**args, "request_id": rid, "product_id": pid}, result,
                                     received_at)
            return result


def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props,
            "required": list(props) if required is None else required,
            "additionalProperties": False}


_STR = {"type": "string"}
OUTPUT_SCHEMAS = {
    # Required / optional exactly as docs/simhours-factory-guide.md's table.
    "describe": _obj({"contract_version": {"type": "string", "enum": ["1"]}, "name": _STR,
                      "version": _STR, "repo_url": _STR,
                      "harnesses": {"type": "array", "items": _STR},
                      "models": {"type": "array", "items": _STR}},
                     required=["contract_version", "name", "version"]),
    "submit_order": _obj({"accepted": {"type": "boolean"}, "product_id": _STR, "message": _STR},
                         required=["accepted"]),
    "order_status": _obj({"state": {"type": "string", "enum": sorted(ORDER_STATES)},
                          "stage": _STR, "note": _STR, "release": _STR},
                         required=["state"]),
    "deliver": _obj({"request_id": _STR, "status": {"type": "string", "enum": list(DELIVER_STATUSES)},
                     "served_by_version": _STR,
                     "summary": {"type": "string", "maxLength": SUMMARY_MAX}},
                    required=["request_id", "status"]),
}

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

for _spec in TOOL_SPECS:
    _spec["outputSchema"] = OUTPUT_SCHEMAS[_spec["name"]]
