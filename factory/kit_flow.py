"""New products and change orders for clients we have no hand-written product for.

new_product (phase 1 has about 60 minutes; budgets from the env):
  discover   generic discovery (HARNESS_DISCOVERY_BUDGET_S, default 600 s)
  repo       product repo made (bot GitHub repo, sandbox remote or local bare),
             issue opened, mold.yaml + desk.json committed: this commit is a
             release on its own (the fallback desk), so a release always exists
  build      the builder (factory/builder.py) when one is configured and time is
             left (HARNESS_BUILD_BUDGET_S, default 1500 s); its gate
             (HARNESS_GATE_BUDGET_S, default 600 s) must pass, else -> fallback
  gate       harness checks (the kit and fallback code run from the harness)
  deploy     1.0.0 from a clean checkout of the product commit; switch
  mark_build_complete with the product repo's commit and URL
  fallback   when the build was not used: a ledger row saying so and why

change: the change's time is recorded first (accept()), then the next mold
(factory/change.py) is committed to the product repo under a new issue, its
values saved as the next named config in the shared state (every version, old
ones included, uses them for tickets opened after the change), the next version
starts from that commit, the router switches, report_change_live, the old
version retires once idle.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path

from apps.kit import mold as moldlib
from apps.kit.state import BEGINNING, State
from apps.kit.world import world_url_ok

from .change import derive
from .costs import chain_figures
from .deployer import kit_policy
from .generic_discovery import GenericDiscovery
from .mcp import release_record
from .product_repo import ProductRepo, RepoError, slug_for

log = logging.getLogger("factory.kit")


def budget(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


def config_name(policy_version: str) -> str:
    return policy_version.split(":", 2)[2] if policy_version.count(":") >= 2 else "v1"


def desk_of(policy_version: str) -> str:
    return policy_version.split(":", 2)[1] if policy_version.count(":") >= 2 else "fallback"


def next_config(deployments: list[dict]) -> str:
    n = max([int(config_name(d["policy_version"])[1:] or 1) for d in deployments
             if d["policy_version"].startswith("kit:")
             and config_name(d["policy_version"])[1:].isdigit()] or [1])
    return f"v{n + 1}"


def _readme(mold: dict, desk: str) -> str:
    rules = "\n".join(f"- **{r.get('id')}** ({', '.join(r.get('sources') or [])}): {r.get('text')}"
                      for r in mold.get("rules") or [])
    return (f"# {mold.get('client') or mold.get('product')}\n\n"
            f"Made by the TRP2 delivery harness. Desk: **{desk}** "
            f"({'a guarded generic desk: a model proposes, code checks every action' if desk == 'fallback' else 'policy.py + actions.py on the harness kit'}).\n\n"
            "`mold.yaml` is what discovery learned (JSON, valid YAML); each rule cites the "
            "question or policy page it came from, and each default says why.\n\n"
            f"## Rules\n\n{rules}\n")


def tools_from_snapshot(run_dir: Path) -> list[dict]:
    try:
        return json.loads((run_dir / "world-tools.json").read_text()).get("tools") or []
    except (OSError, ValueError):
        return []


async def new_product(f, order: dict, product_id: str) -> None:
    """f: the Factory (its store, router, deployer, records, gate, world_client)."""
    oid, run_id = order["order_id"], str(order.get("run_id") or order["order_id"])
    world = order.get("world") or {}
    started = time.monotonic()
    client_name = str(order.get("client_name") or "client")
    slug = slug_for(client_name, product_id)

    # 1. discover
    f._set(order, "discovering", "discover")
    t0 = time.monotonic()
    disc = GenericDiscovery(
        client=f.world_client(world["mcp_url"], world.get("factory_token", "")),
        conversations=f.records.root / "conversations" / f"{run_id}.jsonl",
        run_dir=f.run_dir(order), run_id=run_id, order_id=oid, product=product_id,
        client_name=client_name, request_text=str(order.get("request_text") or ""),
        tools=tools_from_snapshot(f.run_dir(order)),
        budget_s=budget("HARNESS_DISCOVERY_BUDGET_S", 600))
    try:
        summary = await asyncio.to_thread(disc.run)
        mold = summary["mold"]
        outcome = "done"
        note = (f"asked {summary['asked']} ({summary['answered']} answered), "
                f"{summary['pages']} policy pages; mold: {len(mold.get('rules') or [])} rules, "
                f"{len(mold.get('constants') or {})} constants, approval limit "
                f"{(mold.get('approval') or {}).get('limit_cents')} "
                f"({(mold.get('approval') or {}).get('status')}); {mold['built_by']}")
    except Exception as e:     # never leave the client without a desk
        log.exception("discovery failed for %s", oid)
        mold = disc.build_mold("", {}, [])
        outcome, note = "failed", f"discovery error {type(e).__name__}; mold from defaults"
    figures = chain_figures(disc.chain.calls if disc.chain else [])
    f.records.stage(product=product_id, stage="discover", outcome=outcome,
                    seconds=time.monotonic() - t0, harness="factory/generic_discovery",
                    model=figures["model"], tokens=figures["tokens"],
                    cost_usd=figures["cost_usd"], run_id=run_id, order_id=oid,
                    note=note + f"; model calls {figures['calls']}")
    text = moldlib.dump(mold)
    (f.records.root / "mold").mkdir(parents=True, exist_ok=True)
    (f.records.root / "mold" / f"{slug}.yaml").write_text(text)
    f.run_dir(order).mkdir(parents=True, exist_ok=True)
    (f.run_dir(order) / "mold.yaml").write_text(text)

    # 2. product repo: issue + mold + fallback config, committed and pushed
    f._set(order, "building", "repo")
    t0 = time.monotonic()
    repo = ProductRepo(f.workdir, product_id, slug)
    try:
        await asyncio.to_thread(repo.ensure, f"{client_name} support desk, made by the harness")
        issue = await asyncio.to_thread(
            repo.open_issue, f"Build the {client_name} desk (order {oid})",
            f"Order {oid}, run {run_id}.\n\nRequest:\n\n{order.get('request_text') or ''}")
        repo.write({"mold.yaml": text, "desk.json": json.dumps({"desk": "fallback"}) + "\n",
                    "README.md": _readme(mold, "fallback")})
        sha = await asyncio.to_thread(repo.commit, f"#{issue} run {run_id}: mold from discovery; "
                                                   "fallback desk")
    except (RepoError, OSError) as e:
        f._stage(order, product_id, "repo", t0, "failed", note=str(e)[:300])
        raise f.OrderFailed(f"product repo: {e}") from e
    f._stage(order, product_id, "repo", t0, repo.kind, sha,
             note=f"{repo.web_url or repo.kind} issue #{issue}")

    # 3. build (best effort) -> else the fallback desk
    desk, release_sha, why = "fallback", sha, "no builder configured"
    builder = getattr(f, "builder", None)
    phase_left = budget("HARNESS_PHASE1_BUDGET_S", 3300) - (time.monotonic() - started)
    if builder is not None:
        build_budget = min(budget("HARNESS_BUILD_BUDGET_S", 1500) + budget(
            "HARNESS_GATE_BUDGET_S", 600), phase_left - 300)
        if build_budget < 300:
            why = f"not enough phase-1 time left for a build ({int(phase_left)} s)"
        else:
            f._set(order, "building", "build")
            try:
                built = await asyncio.wait_for(
                    builder.build(order, product_id, repo, mold, issue), build_budget)
            except asyncio.TimeoutError:
                built, why = None, f"build and gate over budget ({int(build_budget)} s)"
            except Exception as e:
                log.exception("build failed for %s", oid)
                built, why = None, f"build error {type(e).__name__}: {str(e)[:200]}"
            if built and built.get("sha"):
                desk, release_sha, why = "product", built["sha"], ""
            elif built:
                why = built.get("why") or "build or gate failed"

    # 4. gate (harness checks: the kit and fallback run from the harness code)
    f._set(order, "testing", "gate")
    harness_commit = await f._run_gate(order, product_id)

    # 5. deploy 1.0.0 from the product commit
    f._set(order, "deploying", "deploy")
    t0 = time.monotonic()
    version, cfg = "1.0.0", "v1"
    policy = kit_policy(desk, cfg)
    await asyncio.to_thread(repo.checkout, release_sha, version)
    State(f.deployer.state_db(product_id)).set_policy_change(BEGINNING, cfg, oid)
    from .orders import gateway_env
    gateway = order.get("model_gateway")
    run = await asyncio.to_thread(f.deployer.start, product_id, version, policy,
                                  world["mcp_url"], world.get("app_token", ""),
                                  gateway_env(gateway))
    f.store.save_deployment(product_id, version, policy_version=policy,
                            mcp_url=world["mcp_url"], app_token=world.get("app_token"),
                            factory_token=world.get("factory_token"), order_id=oid,
                            run_id=order.get("run_id"), base_url=run.url, model_gateway=gateway)
    f.router.switch(product_id, version)
    f.store.set_live(product_id, version)
    # live and healthy (deployer.start waits for /health): report first, records after
    notes = (f"{client_name} desk {version}: {desk} desk on the harness kit "
             f"(harness {harness_commit[:12]}); mold {len(mold.get('rules') or [])} rules")
    release = release_record(product_id, version, release_sha, repo.web_url, notes)
    await f._mark_build_complete(order, product_id, world, release, release_sha)
    f._stage(order, product_id, "deploy", t0, "live", release_sha,
             note=f"{version} {policy} pid {run.proc.pid}; harness {harness_commit[:12]}")
    if desk == "fallback":
        f.records.stage(product=product_id, stage="fallback", outcome="used", seconds=0.0,
                        commit=release_sha, run_id=run_id, order_id=oid, note=why)
    f.records.release(product=product_id, version=version, policy=policy, commit=release_sha,
                      virtual_now=order.get("virtual_now"), run_id=order.get("run_id"),
                      order_id=oid, kind="new_product", repo=repo.web_url or repo.remote)
    await asyncio.to_thread(repo.close_issue, issue, f"Released {version} ({release_sha[:12]}).")
    f._set(order, "live", "live", note=f"{version} live ({desk})", release=release)


def accept_change(f, order: dict, product_id: str, live: dict) -> None:
    """Inside submit_order: tickets opened from now follow the next config, on every
    version; its values follow within seconds (desks wait for them)."""
    deployments = f.store.deployments(product_id)
    name = next_config(deployments)
    State(f.deployer.state_db(product_id)).set_policy_change(order["virtual_now"], name,
                                                             order["order_id"])
    order["_kit_config"] = name


async def change(f, order: dict, product_id: str, live: dict, deployments: list[dict]) -> None:
    oid, run_id = order["order_id"], str(order.get("run_id") or order["order_id"])
    effective_at = order.get("virtual_now")
    if not effective_at:
        raise f.OrderFailed("change order has no virtual_now")
    world = {**{"mcp_url": live["mcp_url"], "app_token": live["app_token"],
                "factory_token": live["factory_token"]},
             **{k: v for k, v in (order.get("world") or {}).items() if v}}
    name = order.get("_kit_config") or next_config(deployments)
    state = State(f.deployer.state_db(product_id))
    old_policy = live["policy_version"]
    desk = desk_of(old_policy)
    slug_dir = f.deployer.release_dir(product_id, live["version"])
    mold = moldlib.load(slug_dir / "mold.yaml")

    # 1. next mold and its values (recorded for every version at once)
    f._set(order, "building", "effective")
    t0 = time.monotonic()
    from apps.kit.reader import ModelChain, providers_from_env
    providers = providers_from_env()
    chain = ModelChain(providers, budget=90, timeout=60,
                       user_agent="trp2-factory/1") if providers else None
    mold2, diff = await asyncio.to_thread(derive, mold, str(order.get("request_text") or ""),
                                          oid, chain)
    state.set_policy_change(effective_at, name, oid)
    state.save_config(name, moldlib.config(mold2), replace=True)
    figures = chain_figures(chain.calls if chain else [])
    f.records.stage(product=product_id, stage="effective", outcome="recorded",
                    seconds=time.monotonic() - t0, harness="factory/change",
                    model=figures["model"], tokens=figures["tokens"],
                    cost_usd=figures["cost_usd"], run_id=run_id, order_id=oid,
                    note=f"config {name} for tickets opened from {effective_at}: "
                         f"{json.dumps({k: v for k, v in diff.items() if k != 'rules'})[:400]}")

    # 2. product repo: the mold committed locally (pushed after the report)
    t0 = time.monotonic()
    repo = ProductRepo(f.workdir, product_id, slug_for(str(mold.get("client") or ""),
                                                       product_id))
    try:
        await asyncio.to_thread(repo.ensure)       # the working copy exists: no network
        repo.write({"mold.yaml": moldlib.dump(mold2), "README.md": _readme(mold2, desk)})
        sha = await asyncio.to_thread(repo.commit, f"run {run_id}: change order {oid} ({name})",
                                      False)
    except (RepoError, OSError) as e:
        f._stage(order, product_id, "repo", t0, "failed", note=str(e)[:300])
        raise f.OrderFailed(f"product repo: {e}") from e
    t_repo = time.monotonic() - t0

    # 3. gate, 4. next version beside the old one, switch, report at once
    f._set(order, "testing", "gate")
    harness_commit = await f._run_gate(order, product_id)
    f._set(order, "deploying", "deploy")
    t0 = time.monotonic()
    from .orders import gateway_env, next_version
    version = next_version([d["version"] for d in deployments])
    policy = kit_policy(desk, name)
    await asyncio.to_thread(repo.checkout, sha, version)
    gateway = order.get("model_gateway") or live.get("model_gateway")
    run = await asyncio.to_thread(f.deployer.start, product_id, version, policy,
                                  world["mcp_url"], world.get("app_token", ""),
                                  gateway_env(gateway))
    f.store.save_deployment(product_id, version, policy_version=policy,
                            mcp_url=world["mcp_url"], app_token=world.get("app_token"),
                            factory_token=world.get("factory_token"), order_id=oid,
                            run_id=order.get("run_id"), base_url=run.url, model_gateway=gateway)
    old = f.router.switch(product_id, version)
    f.store.set_live(product_id, version)
    await f._report_change_live(order, product_id, world, version, sha)

    # after the report: records, push, issue
    f._stage(order, product_id, "switch", t0, "live", sha,
             note=f"{old} -> {version} ({policy}); harness {harness_commit[:12]}")
    t0 = time.monotonic()
    issue = None
    try:
        await asyncio.to_thread(repo.push)
        issue = await asyncio.to_thread(
            repo.open_issue, f"Change order {oid}",
            f"Run {run_id}.\n\n{order.get('request_text') or ''}\n\n"
            f"Released as {version} from {sha}.")
        await asyncio.to_thread(repo.close_issue, issue, f"Released {version} ({sha[:12]}).")
        f._stage(order, product_id, "repo", t0, repo.kind, sha,
                 note=f"issue #{issue}; pushed after the report; local commit {t_repo:.1f} s")
    except (RepoError, OSError) as e:
        f._stage(order, product_id, "repo", t0, "failed", sha,
                 note=f"push/issue after the report: {str(e)[:300]}")
    (f.records.root / "mold" / f"{repo.slug}.yaml").write_text(moldlib.dump(mold2))
    f.records.release(product=product_id, version=version, policy=policy, commit=sha,
                      virtual_now=effective_at, run_id=order.get("run_id"), order_id=oid,
                      kind="change", repo=repo.web_url or repo.remote)
    f._set(order, "live", "live", note=f"{version} live (was {old})",
           release=release_record(product_id, version, sha, repo.web_url,
                                  f"change {oid}: {name}"))
    if old and old != version:
        t0 = time.monotonic()
        left = await asyncio.to_thread(f.deployer.retire, product_id, old, f.drain_timeout)
        f.store.remove_deployment(product_id, old)
        f._stage(order, product_id, "retire", t0, "stopped", sha,
                 note=f"{old} stopped; in flight at stop: {left}")
