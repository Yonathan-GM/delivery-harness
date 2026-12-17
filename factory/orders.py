"""The front door's on_order handler: Factory.handle(order, product_id).

new_product: discovering -> building -> testing (gate) -> deploying -> live,
             then mark_build_complete with the release record.
change:      record the change's virtual time in the product's shared state
             first (tickets opened from then on follow it, on whichever version
             serves them), gate, start the new version beside the old one, wait
             for health, switch, report_change_live, then retire the old
             version once its in-flight requests are done.

Any other client with a real (https) world goes through factory/kit_flow.py:
generic discovery, a product repo made by the harness, the builder when one is
configured, else the guarded fallback desk on the kit. Without a real world (the
contract check's synthetic URL) a client gets the generic stub product (apps/stub,
same process/router/blue-green machinery): discovery is view only, 1.0.0 is released with notes "stub product: no builder for this
client", and a change order deploys the next version beside it, switches and
reports it live. The stub answers every deliver "handled" and never calls the
world.

Each stage writes a ledger row; each release a RELEASES.md row. Deployments
(with world tokens) are kept in the front door's store so recover() can start
the live versions again after a restart. Tokens are never logged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from apps.halden.state import BEGINNING, State
from apps.halden.world import ArgAdapter, world_url_ok
from apps.kit.world import ServiceUnavailable, WorldRefused
from frontdoor.config import settings

from . import REPO, kit_flow
from .deployer import STUB_POLICY, Deployer
from .discovery import Discovery, save_view
from .gate import Gate, commit_sha
from .mcp import factory_world, release_record
from .records import Records

log = logging.getLogger("factory")

# Halden change orders -> policy versions (apps/halden/policy.py POLICIES).
HALDEN_CHANGES = [
    (re.compile(r"holiday|45 days|\$150", re.I), "v2"),
]


class OrderFailed(Exception):
    """A stage failed in an expected way: the order ends failed with this note."""


def force_generic() -> bool:
    """HARNESS_FORCE_GENERIC=1: every client, Halden included, goes the unseen-client way
    (generic discovery, builder, examiner, gate, kit desk or fallback). Default off."""
    return os.environ.get("HARNESS_FORCE_GENERIC", "").lower() in ("1", "true", "yes", "on")


def is_halden(order: dict) -> bool:
    if force_generic():
        return False
    text = f"{order.get('client_name', '')} {order.get('request_text', '')}".lower()
    return "halden" in text


STUB_NOTES = "stub product: no builder for this client"
SAMPLES_DIR = "docs/world-samples/halden-2.0.0"   # raw world answers kept to learn shapes


def map_change(text: str) -> str | None:
    for pattern, policy in HALDEN_CHANGES:
        if pattern.search(text or ""):
            return policy
    return None


def gateway_env(gateway) -> dict:
    """The order's optional model_gateway as env for the app's LLM reader. The
    exact shape is unknown until a scenario sends one; read it tolerantly."""
    if not isinstance(gateway, dict):
        return {}
    openai = gateway.get("openai") if isinstance(gateway.get("openai"), dict) else {}
    base = (gateway.get("openai_base_url") or openai.get("base_url")
            or gateway.get("base_url") or gateway.get("url"))
    key = gateway.get("api_key") or gateway.get("key") or openai.get("api_key")
    if not (base and key):
        return {}
    env = {"READER_GATEWAY_BASE_URL": str(base), "READER_GATEWAY_API_KEY": str(key)}
    if gateway.get("model"):
        env["READER_GATEWAY_MODEL"] = str(gateway["model"])
    return env


def next_version(versions: list[str]) -> str:
    minors = [int(v.split(".")[1]) for v in versions if re.fullmatch(r"1\.\d+\.0", v)]
    return f"1.{max(minors) + 1 if minors else 0}.0"


class Factory:
    OrderFailed = OrderFailed

    def __init__(self, store, router, workdir: str | Path | None = None,
                 records: Records | None = None, gate: Gate | None = None,
                 deployer: Deployer | None = None, repo: str | Path = REPO,
                 repo_url: str | None = None, world_client=factory_world,
                 drain_timeout: float | None = None, builder=None):
        self.store, self.router, self.repo = store, router, Path(repo)
        self.workdir = Path(workdir or settings.workdir)
        self.records = records or Records()
        self.gate = gate or Gate(self.repo)
        self.deployer = deployer or Deployer(self.workdir, router, self.repo)
        self.repo_url = repo_url if repo_url is not None else settings.repo_url
        self.world_client = world_client
        self.drain_timeout = drain_timeout or settings.deliver_deadline
        self.builder = builder
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------ helpers
    def _stage(self, order: dict, product_id: str, stage: str, t0: float, outcome: str,
               commit: str | None = None, harness: str = "factory", note: str = "") -> None:
        self.records.stage(product=product_id, stage=stage, outcome=outcome,
                           seconds=time.monotonic() - t0, commit=commit, harness=harness,
                           run_id=order.get("run_id"), order_id=order["order_id"], note=note)

    def _set(self, order: dict, state: str, stage: str, note: str = "", release=None) -> None:
        """Order status, scoped to the order's run (order_ids repeat across runs)."""
        self.store.update_order(order["order_id"], order.get("run_id"), state=state,
                                stage=stage, note=note, release=release)

    async def _run_gate(self, order: dict, product_id: str) -> str:
        t0 = time.monotonic()
        result = await asyncio.to_thread(self.gate.run)
        commit = await asyncio.to_thread(commit_sha, self.repo)
        self._stage(order, product_id, "gate", t0, "passed" if result.passed else "failed",
                    commit, harness="pytest", note=result.note)
        if not result.passed:
            raise OrderFailed(result.note)
        return commit

    async def discover(self, order: dict, product_id: str) -> tuple[str, str]:
        """view + ask_person (rosa, tomas, ivy, sam) -> conversations/<run_id>.jsonl and
        mold/halden.yaml (factory/discovery.py). Returns (outcome, note) for the
        ledger. Never fails the order: the policy constants stay as coded."""
        world = order.get("world") or {}
        if not world_url_ok(world.get("mcp_url")):
            return "skipped", "world mcp_url is not https://"
        run_id = str(order.get("run_id") or order["order_id"])
        discovery = Discovery(
            client=self.world_client(world["mcp_url"], world.get("factory_token", "")),
            conversations=self.records.root / "conversations" / f"{run_id}.jsonl",
            mold_path=self.records.root / "mold" / "halden.yaml",
            run_id=run_id, order_id=order["order_id"],
            view_sample=self.records.root / SAMPLES_DIR / "view.json")
        try:
            s = await asyncio.to_thread(discovery.run)
        except Exception as e:
            log.exception("discovery for %s failed", order["order_id"])
            return "failed", f"discovery error: {type(e).__name__}"
        note = (f"asked {s['asked']} ({s['answered']} answered); mold: {s['confirmed']} "
                f"confirmed, {s['defaults']} defaults, {s['disagreements']} disagreements")
        return ("flagged" if s["disagreements"] else "done"), note

    async def accept(self, order: dict, product_id: str) -> None:
        """Runs inside submit_order, before it answers: a change order takes
        effect at its virtual_now for every ticket opened from then on, even
        those that reach the old version before the switch."""
        if order.get("kind") != "change" or not order.get("virtual_now"):
            return
        live = next((d for d in self.store.deployments(product_id) if d["live"]), None)
        if live and live["policy_version"].startswith("kit:"):
            kit_flow.accept_change(self, order, product_id, live)
            return
        policy = map_change(order.get("request_text", ""))
        if policy and self.store.deployments(product_id):
            State(self.deployer.state_db(product_id)).set_policy_change(
                order["virtual_now"], policy, order["order_id"])

    def run_dir(self, order: dict) -> Path:
        return self.workdir / str(order.get("run_id") or order["order_id"])

    def is_halden_product(self, order: dict, product_id: str) -> bool:
        """A change order follows the product's live version; a new one its client."""
        live = next((d for d in self.store.deployments(product_id) if d["live"]), None)
        if order.get("kind") == "change" and live:
            return live["policy_version"] not in (STUB_POLICY,) and \
                not live["policy_version"].startswith("kit:")
        return is_halden(order)

    async def snapshot_world_tools(self, order: dict, product_id: str) -> list[str] | None:
        """Start of every run: the world's tools/list (factory token) saved to
        work/<run_id>/world-tools.json. For Halden every mismatch against OPS in
        apps/halden/world.py is logged; other clients' tools are saved without a
        check. None if not called."""
        world = order.get("world") or {}
        if not world_url_ok(world.get("mcp_url")):
            return None
        t0 = time.monotonic()
        try:
            client = self.world_client(world["mcp_url"], world.get("factory_token", ""))
            tools = await asyncio.to_thread(client.list_tools)
        except Exception as e:  # the run goes on with default argument names
            self._stage(order, product_id, "world_tools", t0, "failed", note=type(e).__name__)
            return None
        # The factory token sees factory tools; the app token sees the live services.
        halden = self.is_halden_product(order, product_id)
        issues = ([i for i in ArgAdapter(tools).check() if "not in the world's tools/list" not in i]
                  if halden else [])
        path = self.run_dir(order) / "world-tools.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcp_url": world["mcp_url"], "token": "factory",
                                    "checked_against": "halden" if halden else None,
                                    "tools": tools, "mismatches": issues}, indent=2) + "\n")
        self._stage(order, product_id, "world_tools", t0, "saved",
                    note=f"{len(tools)} tools; " + (f"{len(issues)} argument mismatches"
                                                    if halden else "not checked (not Halden)"))
        return issues

    async def handle(self, order: dict, product_id: str) -> None:
        order.setdefault("_t_received", time.monotonic())   # for order -> report time
        lock = self._locks.setdefault(product_id, asyncio.Lock())
        async with lock:  # one order at a time per product
            try:
                if order["kind"] == "new_product":
                    await self.snapshot_world_tools(order, product_id)
                    await self._new_product(order, product_id)
                else:   # nothing on the network before report_change_live
                    await self._change(order, product_id)
                    await self.snapshot_world_tools(order, product_id)
            except OrderFailed as e:
                log.warning("order %s failed: %s", order["order_id"], e)
                self._set(order, "failed", "failed", note=str(e)[:500])

    # ------------------------------------------------------------ new product
    async def _new_product(self, order: dict, product_id: str) -> None:
        oid = order["order_id"]
        world = order.get("world") or {}
        t0 = time.monotonic()
        if not is_halden(order):
            if world_url_ok(world.get("mcp_url")) and \
                    os.environ.get("HARNESS_UNSEEN", "kit") != "stub":
                self._stage(order, product_id, "analyse", t0, "kit",
                            note=("HARNESS_FORCE_GENERIC=1: treated as unseen; " if force_generic()
                                  else "unseen client: ")
                            + "generic discovery, kit product or fallback desk")
                await kit_flow.new_product(self, order, product_id)
                return
            self._stage(order, product_id, "analyse", t0, "stub", note=STUB_NOTES)
            await self._stub_new_product(order, product_id)
            return
        if not world.get("mcp_url"):
            raise OrderFailed("order has no world.mcp_url")

        self._set(order, "discovering", "discover")
        t0 = time.monotonic()
        outcome, note = await self.discover(order, product_id)
        self._stage(order, product_id, "discover", t0, outcome, note=note)

        self._set(order, "building", "build")
        t0 = time.monotonic()
        self._stage(order, product_id, "build", t0, "skipped",
                    note="no code generation yet: apps/halden is in the harness repo")

        self._set(order, "testing", "gate")
        commit = await self._run_gate(order, product_id)

        self._set(order, "deploying", "deploy")
        t0 = time.monotonic()
        version, policy = "1.0.0", "v1"
        State(self.deployer.state_db(product_id)).set_policy_change(BEGINNING, policy, oid)
        gateway = order.get("model_gateway")
        run = await asyncio.to_thread(self.deployer.start, product_id, version, policy,
                                      world["mcp_url"], world.get("app_token", ""),
                                      gateway_env(gateway))
        self.store.save_deployment(product_id, version, policy_version=policy,
                                   mcp_url=world["mcp_url"], app_token=world.get("app_token"),
                                   factory_token=world.get("factory_token"), order_id=oid,
                                   run_id=order.get("run_id"),
                                   base_url=run.url, model_gateway=gateway)
        self.router.switch(product_id, version)
        self.store.set_live(product_id, version)
        release = release_record(product_id, version, commit, self.repo_url,
                                 f"Halden Trail refund desk {version}, returns policy {policy}; "
                                 f"gate: checks passed")
        await self._mark_build_complete(order, product_id, world, release, commit)
        self._stage(order, product_id, "deploy", t0, "live", commit,
                    note=f"{version} policy {policy} pid {run.proc.pid}")
        self.records.release(product=product_id, version=version, policy=policy, commit=commit,
                             virtual_now=order.get("virtual_now"), run_id=order.get("run_id"),
                             order_id=oid, kind="new_product")
        self._set(order, "live", "live", note=f"{version} live", release=release)

    # ------------------------------------------------------------ stub product
    @staticmethod
    def _since_order(order: dict) -> str:
        t = order.get("_t_received")
        return f"order -> report {time.monotonic() - t:.1f} s" if t else ""

    async def _mark_build_complete(self, order, product_id, world, release, commit) -> None:
        """Called as soon as the version is live and healthy; records come after."""
        t0 = time.monotonic()
        if world_url_ok(world.get("mcp_url")):
            client = self.world_client(world["mcp_url"], world.get("factory_token", ""))
            try:
                await asyncio.to_thread(client.mark_build_complete, order["order_id"], release)
            except (WorldRefused, ServiceUnavailable) as e:
                self._stage(order, product_id, "mark_build_complete", t0, "failed", commit,
                            note=f"{self._since_order(order)}; {str(e)[:300]}")
                raise
            self._stage(order, product_id, "mark_build_complete", t0, "ok", commit,
                        note=self._since_order(order))
        else:  # e.g. the contract check's synthetic mcp_url
            self._stage(order, product_id, "mark_build_complete", t0, "skipped", commit,
                        note="world mcp_url is not https://")

    async def _report_change_live(self, order, product_id, world, version, commit) -> bool:
        """Called right after the router switch. A refusal (e.g. run_ended) is recorded,
        not raised: the version is live either way and its records still follow."""
        t0 = time.monotonic()
        if not world_url_ok(world.get("mcp_url")):
            self._stage(order, product_id, "report_change_live", t0, "skipped", commit,
                        note="world mcp_url is not https://")
            return False
        client = self.world_client(world["mcp_url"], world.get("factory_token", ""))
        try:
            await asyncio.to_thread(client.report_change_live, order["order_id"], version, commit)
        except (WorldRefused, ServiceUnavailable) as e:
            log.warning("report_change_live for %s failed: %s", order["order_id"], e)
            self._stage(order, product_id, "report_change_live", t0, "failed", commit,
                        note=f"{self._since_order(order)}; {str(e)[:300]}")
            return False
        self._stage(order, product_id, "report_change_live", t0, "ok", commit,
                    note=self._since_order(order))
        return True

    async def _stub_discover(self, order: dict, product_id: str) -> None:
        world = order.get("world") or {}
        t0 = time.monotonic()
        if not world_url_ok(world.get("mcp_url")):
            self._stage(order, product_id, "discover", t0, "skipped",
                        note="world mcp_url is not https://")
            return
        run_id = str(order.get("run_id") or order["order_id"])
        row = await asyncio.to_thread(
            save_view, self.world_client(world["mcp_url"], world.get("factory_token", "")),
            self.records.root / "conversations" / f"{run_id}.jsonl", run_id, order["order_id"])
        failed = "outcome" in row
        self._stage(order, product_id, "discover", t0, "failed" if failed else "done",
                    note=row["outcome"] if failed else
                    f"view saved ({len(row.get('people') or [])} people); no questions (stub)")

    async def _stub_new_product(self, order: dict, product_id: str) -> None:
        oid = order["order_id"]
        world = order.get("world") or {}
        self._set(order, "discovering", "discover")
        await self._stub_discover(order, product_id)

        self._set(order, "testing", "gate")
        commit = await self._run_gate(order, product_id)

        self._set(order, "deploying", "deploy")
        t0 = time.monotonic()
        version = "1.0.0"
        run = await asyncio.to_thread(self.deployer.start, product_id, version, STUB_POLICY,
                                      "", "")
        self.store.save_deployment(product_id, version, policy_version=STUB_POLICY,
                                   mcp_url=world.get("mcp_url"), app_token=None,
                                   factory_token=world.get("factory_token"), order_id=oid,
                                   run_id=order.get("run_id"),
                                   base_url=run.url)
        self.router.switch(product_id, version)
        self.store.set_live(product_id, version)
        self._stage(order, product_id, "deploy", t0, "live", commit,
                    note=f"{version} stub pid {run.proc.pid}")

        release = release_record(product_id, version, commit, self.repo_url, STUB_NOTES)
        await self._mark_build_complete(order, product_id, world, release, commit)
        self.records.release(product=product_id, version=version, policy=STUB_POLICY,
                             commit=commit, virtual_now=order.get("virtual_now"),
                             run_id=order.get("run_id"), order_id=oid, kind="new_product")
        self._set(order, "live", "live", note=f"{version} live (stub)", release=release)

    async def _stub_change(self, order: dict, product_id: str, live: dict,
                           deployments: list[dict]) -> None:
        oid = order["order_id"]
        world = {"mcp_url": live["mcp_url"], "factory_token": live["factory_token"],
                 **{k: v for k, v in (order.get("world") or {}).items() if v}}
        self._set(order, "testing", "gate")
        commit = await self._run_gate(order, product_id)

        self._set(order, "deploying", "deploy")
        t0 = time.monotonic()
        version = next_version([d["version"] for d in deployments])
        run = await asyncio.to_thread(self.deployer.start, product_id, version, STUB_POLICY,
                                      "", "")
        self.store.save_deployment(product_id, version, policy_version=STUB_POLICY,
                                   mcp_url=world.get("mcp_url"), app_token=None,
                                   factory_token=world.get("factory_token"), order_id=oid,
                                   run_id=order.get("run_id"),
                                   base_url=run.url)
        old = self.router.switch(product_id, version)
        self.store.set_live(product_id, version)
        self._stage(order, product_id, "switch", t0, "live", commit,
                    note=f"{old} -> {version} (stub)")

        await self._report_change_live(order, product_id, world, version, commit)
        self.records.release(product=product_id, version=version, policy=STUB_POLICY,
                             commit=commit, virtual_now=order.get("virtual_now"),
                             run_id=order.get("run_id"), order_id=oid, kind="change")
        self._set(order, "live", "live", note=f"{version} live (was {old}; stub)",
                  release=release_record(product_id, version, commit, self.repo_url,
                                         f"{STUB_NOTES}; change applied as {version}"))
        if old and old != version:
            t0 = time.monotonic()
            left = await asyncio.to_thread(self.deployer.retire, product_id, old,
                                           self.drain_timeout)
            self.store.remove_deployment(product_id, old)
            self._stage(order, product_id, "retire", t0, "stopped", commit,
                        note=f"{old} stopped; in flight at stop: {left}")

    # ------------------------------------------------------------ change
    async def _change(self, order: dict, product_id: str) -> None:
        oid = order["order_id"]
        deployments = self.store.deployments(product_id)
        live = next((d for d in deployments if d["live"]), None)
        if not live:
            raise OrderFailed(f"no live version of {product_id}")
        if live["policy_version"] == STUB_POLICY:
            await self._stub_change(order, product_id, live, deployments)
            return
        if live["policy_version"].startswith("kit:"):
            await kit_flow.change(self, order, product_id, live, deployments)
            return
        policy = map_change(order.get("request_text", ""))
        if not policy:
            raise OrderFailed("change order not understood (no policy mapping)")
        effective_at = order.get("virtual_now")
        if not effective_at:
            raise OrderFailed("change order has no virtual_now")
        world = {**{"mcp_url": live["mcp_url"], "app_token": live["app_token"],
                    "factory_token": live["factory_token"]},
                 **{k: v for k, v in (order.get("world") or {}).items() if v}}

        # 1. The change applies from its arrival, on every version (already
        #    recorded by accept(); recorded again here in case it was not).
        self._set(order, "building", "effective")
        t0 = time.monotonic()
        state = State(self.deployer.state_db(product_id))
        state.set_policy_change(effective_at, policy, oid)
        self._stage(order, product_id, "effective", t0, "recorded",
                    note=f"policy {policy} for tickets opened from {effective_at}")

        # 2. Gate. On failure the change is withdrawn.
        self._set(order, "testing", "gate")
        try:
            commit = await self._run_gate(order, product_id)
        except OrderFailed:
            state.remove_policy_change(effective_at)
            raise

        # 3. New version beside the old one, then switch.
        self._set(order, "deploying", "deploy")
        t0 = time.monotonic()
        version = next_version([d["version"] for d in deployments])
        gateway = order.get("model_gateway") or live.get("model_gateway")
        run = await asyncio.to_thread(self.deployer.start, product_id, version, policy,
                                      world["mcp_url"], world.get("app_token", ""),
                                      gateway_env(gateway))
        self.store.save_deployment(product_id, version, policy_version=policy,
                                   mcp_url=world["mcp_url"], app_token=world.get("app_token"),
                                   factory_token=world.get("factory_token"), order_id=oid,
                                   run_id=order.get("run_id"),
                                   base_url=run.url, model_gateway=gateway)
        old = self.router.switch(product_id, version)
        self.store.set_live(product_id, version)
        await self._report_change_live(order, product_id, world, version, commit)
        self._stage(order, product_id, "switch", t0, "live", commit,
                    note=f"{old} -> {version} (policy {policy})")
        self.records.release(product=product_id, version=version, policy=policy, commit=commit,
                             virtual_now=effective_at, run_id=order.get("run_id"),
                             order_id=oid, kind="change")
        self._set(order, "live", "live", note=f"{version} live (was {old})",
                  release=release_record(product_id, version, commit, self.repo_url,
                                         f"change: policy {policy}"))

        # 4. Retire the old version once nothing is in flight on it.
        if old and old != version:
            t0 = time.monotonic()
            left = await asyncio.to_thread(self.deployer.retire, product_id, old,
                                           self.drain_timeout)
            self.store.remove_deployment(product_id, old)
            self._stage(order, product_id, "retire", t0, "stopped", commit,
                        note=f"{old} stopped; in flight at stop: {left}")

    # ------------------------------------------------------------ restart
    def _recoverable_runs(self, deployments: list[dict]) -> set[str]:
        """Runs whose products come back after a restart: only those still open (the
        order's world.expires_at, wall-clock time, is in the future). A run without
        expires_at, or a closed one, is not restored, however recent."""
        open_runs = set()
        for d in deployments:
            run_id = d.get("run_id") or ""
            row = self.store.get_order(d["order_id"], run_id) if d.get("order_id") else None
            if row is None:
                continue
            expires = (json.loads(row["payload"]).get("world") or {}).get("expires_at")
            try:
                if expires and datetime.fromisoformat(
                        str(expires).replace("Z", "+00:00")) > datetime.now(timezone.utc):
                    open_runs.add(run_id)
            except ValueError:
                pass
        return open_runs

    async def recover(self) -> list[tuple[str, str]]:
        """Start each product's live version again after a front door restart, for
        runs that are still open (or the most recent run). Others are forgotten."""
        started = []
        deployments = self.store.deployments()
        runs = self._recoverable_runs([d for d in deployments if d["live"]])
        for d in deployments:
            if not d["live"]:  # its process died with the old front door
                self.store.remove_deployment(d["product_id"], d["version"])
                continue
            if (d.get("run_id") or "") not in runs:
                self.store.remove_deployment(d["product_id"], d["version"])
                self.records.stage(product=d["product_id"], stage="recover", outcome="skipped",
                                   seconds=0.0, order_id=d["order_id"], run_id=d.get("run_id"),
                                   note=f"{d['version']} not restarted: run closed")
                continue
            t0 = time.monotonic()
            run = await asyncio.to_thread(self.deployer.start, d["product_id"], d["version"],
                                          d["policy_version"], d["mcp_url"], d["app_token"],
                                          gateway_env(d["model_gateway"]))
            self.store.save_deployment(d["product_id"], d["version"],
                                       policy_version=d["policy_version"], mcp_url=d["mcp_url"],
                                       app_token=d["app_token"],
                                       factory_token=d["factory_token"],
                                       order_id=d["order_id"], base_url=run.url,
                                       model_gateway=d["model_gateway"], run_id=d.get("run_id"))
            self.router.switch(d["product_id"], d["version"])
            self.store.set_live(d["product_id"], d["version"])
            self.records.stage(product=d["product_id"], stage="recover", outcome="live",
                               seconds=time.monotonic() - t0, order_id=d["order_id"],
                               note=f"{d['version']} restarted on {run.url}")
            started.append((d["product_id"], d["version"]))
        return started
