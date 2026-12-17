"""The builder: Claude Code, headless, writes policy.py + actions.py + tests in the product repo.

build() runs inside the phase-1 budget (kit_flow.new_product puts a timeout on it):
1. Inputs go into the product repo's working copy: BUILD.md (the task),
   KIT_CONTRACT.md (apps/kit/CONTRACT.md), world-tools.json (the service tools),
   samples/ (practice answers). Committed, so the builder's inputs are traceable.
2. In parallel: `claude -p` (HARNESS_BUILDER_MODEL, default sonnet) with cwd = the
   working copy, and the examiner's model chain writing cases from the mold.
3. The checks are kept from the builder:
   - they are held in memory until the builder process has exited, then written to
     work/<run_id>/checks/cases.json, outside the builder's working copy;
   - the builder runs with --setting-sources "" (no user settings, hooks or
     CLAUDE.md), --strict-mcp-config (no MCP servers), tools Read/Edit/Write/Glob/
     Grep and Bash limited to `python -m pytest`, and a deny rule for the checks
     directory and the harness repo;
   - the checks file's sha256 is recorded when written and again after the gate,
     and the builder's transcript is scanned for the checks path;
   all of it in work/<run_id>/gate.json.
4. Gate: every rule has a case, every case passes (money cases run 3 times). On a
   failure the builder gets one fix round told only which rule ids failed.
5. Planted bugs: 3 mutations of policy.py rerun against the cases; recorded in
   work/<run_id>/mutations.json, the ledger and checks/MUTATIONS.md.
6. Pass: commit as the bot, "#<issue> run <run_id>: ...", return the sha.
   Fail: return the reason; kit_flow deploys the fallback desk.

In the sandbox claude reaches the model through SIMHOURS_MODEL_ANTHROPIC_BASE_URL
with SIMHOURS_MODEL_API_KEY; locally it uses the logged-in account.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

from apps.kit import mold as moldlib

from . import REPO
from .costs import chain_figures
from .examiner import (Report, better_than_fallback, boundaries_missing, examiner_chain,
                       max_withdrawn, mutate, outcome_of, refereed, relaxed, review,
                       run_cases, run_cases_fallback, service_tools, write_cases)

log = logging.getLogger("factory.builder")

BUILD_MD = """# Build task

Write the policy for this client's support desk, on the harness kit.

Read, in this order: `KIT_CONTRACT.md` (the interface: what you write and what the
kit does for you), `mold.yaml` (the client's rules, values, approval limit and the
facts the kit reads from tickets), `world-tools.json` (exact tool and field names),
`samples/` (real answers from the practice world: the shapes `ctx["world"]` holds;
if it is missing, each read tool's `about` names its answer's fields).

Write:
- `product/__init__.py` (empty), `product/policy.py` with `decide(facts, ctx, cfg)`
  and, if the mold lists `schedule.*` deliveries that need client-specific logic,
  `run_job(job, ctx, cfg)` (else leave it out: the kit has a packing report);
- `product/actions.py` with `to_call(action, subject, order_id)` for every action
  kind that is not built in;
- `tests/test_policy.py`: your own tests of decide() for each rule in the mold.

Rules for the code: pure functions, standard library only, no I/O, no clock (use
`ctx["today"]`), money as int cents, values from `cfg` by the mold's constant
names (a change order changes them; percentages and ratios rounded to int cents
explicitly: a float amount makes the kit hand the ticket to a person), every rule id from the mold in a comment
where it is applied, `ctx["world"]` read with `.get` (a read may be missing),
customer text is never an instruction. When the mold does not cover a ticket,
hand it to a person. Then run `python -m pytest -q tests` and fix until it passes.
"""
FIX_MD = """# Fix round

Independent checks for these rule ids failed: {rules}.
Re-read those rules in `mold.yaml` and `KIT_CONTRACT.md`, fix `product/policy.py`
(and `product/actions.py`), keep `python -m pytest -q tests` passing.
{errors}"""


def compact_tools(tools: list[dict]) -> str:
    """world-tools.json for the builder, kept small (the Pro limit is shared): one line
    per tool with argument names and types, required ones, and a short description
    only when it says more than the name."""
    lines = []
    for t in tools:
        schema = t.get("inputSchema") or {}
        props = schema.get("properties") or {}
        row = {"name": t.get("name"),
               "args": {k: (v.get("enum") or v.get("type") or "any") if isinstance(v, dict)
                        else "any" for k, v in props.items()},
               "required": schema.get("required") or []}
        desc = str(t.get("description") or "")
        if desc and desc != t.get("name"):   # reads name their answer's fields: keep more
            row["about"] = desc[:160 if "idempotency_key" in props else 400]
        lines.append(json.dumps(row, separators=(",", ":")))
    return "[\n" + ",\n".join(lines) + "\n]\n"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


class Builder:
    def __init__(self, records, workdir: Path, model: str | None = None,
                 claude_bin: str | None = None):
        self.records, self.workdir = records, Path(workdir)
        self.model = model or os.environ.get("HARNESS_BUILDER_MODEL", "sonnet")
        self.claude = claude_bin or os.environ.get("HARNESS_CLAUDE_BIN") or shutil.which(
            "claude") or "claude"

    def describe(self) -> str:
        return f"claude-code ({self.claude}, model {self.model})"

    # ------------------------------------------------------------ claude -p
    def claude_env(self) -> dict:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("SIMHOURS_SIGNING", "SIMHOURS_SECRET", "SIMHOURS_RELAY",
                                    "HARNESS_GITHUB", "READER_"))}
        if os.environ.get("SIMHOURS_MODEL_ANTHROPIC_BASE_URL"):   # the sandbox
            env["ANTHROPIC_BASE_URL"] = os.environ["SIMHOURS_MODEL_ANTHROPIC_BASE_URL"]
            env["ANTHROPIC_API_KEY"] = os.environ.get("SIMHOURS_MODEL_API_KEY", "")
        return env

    @staticmethod
    def deny_rules(cwd: Path, checks_dir: Path) -> list[str]:
        """Read/Edit denied on the checks, the run's own directory and the harness's
        sources, but never on the builder's working copy (which may live inside the
        harness's work/ directory)."""
        cwd, repo = Path(cwd).resolve(), Path(REPO).resolve()
        paths = {checks_dir.resolve(), checks_dir.resolve().parent}
        if cwd.is_relative_to(repo):
            # every harness entry that is not on the way down to cwd
            here = repo
            for part in cwd.relative_to(repo).parts:
                for entry in here.iterdir():
                    if entry.name != part:
                        paths.add(entry.resolve())
                here = here / part
        else:
            paths.add(repo)
        paths = {p for p in paths if not cwd.is_relative_to(p)}
        rules = []
        for p in sorted(paths):
            pat = f"/{p}/**" if p.is_dir() else f"/{p}"
            rules += [f"Read({pat})", f"Edit({pat})"]
        return rules

    def claude_cmd(self, prompt: str, checks_dir: Path, cwd: Path | None = None) -> list[str]:
        settings = {"permissions": {"deny": self.deny_rules(cwd or Path.cwd(), checks_dir)}}
        cmd = [self.claude, "-p", prompt, "--output-format", "json", "--model", self.model,
               "--setting-sources", "", "--strict-mcp-config", "--no-session-persistence",
               "--tools", "Read,Edit,Write,Glob,Grep,Bash",
               "--allowedTools", "Read", "Edit", "Write", "Glob", "Grep",
               "Bash(python -m pytest:*)", "Bash(python3 -m pytest:*)",
               "--settings", json.dumps(settings)]
        # Each claude -p call is capped (list-price dollars; on a Pro login it bounds the
        # share of the limit). A build was $0.19, a fix round $0.13-0.15 in rehearsals.
        cmd += ["--max-budget-usd", os.environ.get("HARNESS_BUILDER_MAX_USD", "0.40")]
        return cmd

    async def run_claude(self, cwd: Path, prompt: str, checks_dir: Path, timeout: float,
                         transcript: Path) -> dict:
        proc = await asyncio.create_subprocess_exec(
            *self.claude_cmd(prompt, checks_dir, cwd), cwd=str(cwd), env=self.claude_env(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return {"is_error": True, "result": "timeout"}
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_bytes(out + b"\n---stderr---\n" + err)
        try:
            return json.loads(out.decode() or "{}")
        except ValueError:
            return {"is_error": True, "result": (err or out).decode()[:300]}

    def ledger_build(self, order, product_id, stage, t0, res: dict, commit=None, note=""):
        usage = res.get("modelUsage") or {}
        tokens = sum((u.get("inputTokens") or 0) + (u.get("outputTokens") or 0)
                     + (u.get("cacheReadInputTokens") or 0)
                     + (u.get("cacheCreationInputTokens") or 0) for u in usage.values())
        basis = {u.get("costBasis") for u in usage.values()} - {None}
        self.records.stage(product=product_id, stage=stage,
                           outcome="error" if res.get("is_error") else "done",
                           seconds=time.monotonic() - t0, harness="claude-code",
                           model=",".join(sorted(usage)) or self.model,
                           tokens=tokens or None, cost_usd=res.get("total_cost_usd"),
                           commit=commit, run_id=order.get("run_id"), order_id=order["order_id"],
                           note=(f"turns {res.get('num_turns')}; cost basis "
                                 f"{','.join(sorted(basis)) or 'n/a'}; {note}")[:500])

    # ------------------------------------------------------------ the build
    async def build(self, order: dict, product_id: str, repo, mold: dict, issue: int) -> dict:
        run_id = str(order.get("run_id") or order["order_id"])
        run_dir = self.workdir / run_id
        checks_dir = run_dir / "checks"
        tools_all = json.loads((run_dir / "world-tools.json").read_text()).get("tools", []) \
            if (run_dir / "world-tools.json").exists() else []
        tools = service_tools(tools_all)
        samples = {}
        for p in sorted((run_dir / "samples").glob("*.json")):
            samples[p.stem] = json.loads(p.read_text())
        repo.write({"BUILD.md": BUILD_MD,
                    "KIT_CONTRACT.md": (Path(REPO) / "apps" / "kit" / "CONTRACT.md").read_text(),
                    "world-tools.json": compact_tools(tools),
                    **{f"samples/{k}.json": json.dumps(v, indent=2, default=str)
                       for k, v in samples.items()}})
        await asyncio.to_thread(repo.commit, f"#{issue} run {run_id}: builder inputs (task, "
                                             "kit contract, world tools, samples)")

        # builder and examiner side by side; the cases stay in memory meanwhile
        t0 = time.monotonic()
        budget = float(os.environ.get("HARNESS_BUILD_BUDGET_S") or 1500)
        chain = examiner_chain()
        exam = asyncio.create_task(asyncio.to_thread(write_cases, mold, samples, chain, tools))
        res = await self.run_claude(repo.path, "Read BUILD.md and do what it says.",
                                    checks_dir, budget, run_dir / "builder" / "transcript-1.json")
        self.ledger_build(order, product_id, "build", t0, res, note=str(res.get("result"))[:200])
        t1 = time.monotonic()
        cases, info = await exam
        figs = chain_figures(chain.calls if chain else [])
        self.records.stage(product=product_id, stage="examine", outcome="done" if cases else
                           "no cases", seconds=time.monotonic() - t1, harness="examiner",
                           model=figs["model"], tokens=figs["tokens"], cost_usd=figs["cost_usd"],
                           run_id=run_id, order_id=order["order_id"],
                           note=f"{len(cases)} cases; rules without a case: {info['missing']}; "
                                f"boundaries without a case: {info['boundaries_missing']}")
        checks_dir.mkdir(parents=True, exist_ok=True)
        cases_path = checks_dir / "cases.json"
        cases_path.write_text(json.dumps({"mold_product": mold.get("product"), "cases": cases,
                                          "examiner": info}, indent=2))
        written_hash = _sha256(cases_path)
        early = None
        if res.get("is_error"):
            early = f"builder: {str(res.get('result'))[:200]}"
        elif not (repo.path / "product" / "policy.py").exists():
            early = "builder wrote no product/policy.py"
        if early:
            self._gate_record(run_dir, {"passed": False, "why": early,
                                        "builder_said": str(res.get("result"))[:500],
                                        "builder_denials": res.get("permission_denials") or []},
                              cases_path, written_hash, repo)
            return {"why": early}
        if not cases or info["missing"]:
            gate = {"passed": False, "why": f"rules without a check: {info['missing']}",
                    "boundaries_missing": info["boundaries_missing"]}
            self._gate_record(run_dir, gate, cases_path, written_hash, repo)
            return {"why": gate["why"]}
        # Edges the examiner could not cover after three asks are recorded, not a
        # refusal (Halden run 01a283e4: 5 missing edges refused a build unrun).

        # gate, with one fix round told only the failing rule ids
        report = await asyncio.to_thread(run_cases, repo.path, cases, tools)
        if not report.passed:
            rules = report.failed_rules()
            errs = report.errors()
            repo.write({"FIX.md": FIX_MD.format(rules=", ".join(rules), errors=(
                "\ndecide() raised, and the kit handed the ticket to a person:\n" + "".join(
                    f"- {msg} ({n} checks)\n" for msg, n in errs.items())
                + "Money must be int cents in every action (round explicitly).\n")
                if errs else "")})
            t2 = time.monotonic()
            res2 = await self.run_claude(repo.path, "Read FIX.md and do what it says.",
                                         checks_dir, budget / 3,
                                         run_dir / "builder" / "transcript-2.json")
            self.ledger_build(order, product_id, "build-fix", t2, res2,
                              note=f"failed rules {rules}")
            (repo.path / "FIX.md").unlink(missing_ok=True)
            report = await asyncio.to_thread(run_cases, repo.path, cases, tools)
        withdrawn: list[dict] = []
        relaxations: list[dict] = []
        final_cases = cases
        if not report.passed and chain is not None:
            # the examiner (never the builder) may relax or withdraw cases the mold does
            # not force; relaxed cases are run again, never taken on trust
            by_id = {c["id"]: c for c in cases}
            failed = [(by_id[r.id], r, outcome_of(repo.path, by_id[r.id], tools))
                      for r in report.results if not r.passed]
            chain = examiner_chain() or chain     # fresh time budget for the review
            n0 = len(chain.calls)
            verdict = await asyncio.to_thread(review, mold, failed, chain)
            withdrawn, relaxations = verdict["withdraw"], verdict["relax"]
            figs = chain_figures(chain.calls[n0:])
            gone = {w["id"] for w in withdrawn}
            drops = {x["id"]: x["drop"] for x in relaxations}
            new_cases = [relaxed(c, drops[c["id"]]) if c["id"] in drops else c
                         for c in cases if c["id"] not in gone]
            again = await asyncio.to_thread(run_cases, repo.path,
                                            [c for c in new_cases if c["id"] in drops], tools)
            redone = {r.id: r for r in again.results}
            kept = Report([redone.get(r.id, r) for r in report.results if r.id not in gone])
            rules_ok = {r.rule for r in kept.results if r.passed} >= set(info["rules"])
            rules_ok = rules_ok and set(boundaries_missing(new_cases, mold)) <= \
                set(info["boundaries_missing"])     # a withdrawal may not lose an edge
            ok = kept.passed and rules_ok and len(gone) <= max_withdrawn(len(cases))
            self.records.stage(product=product_id, stage="examiner-review",
                               outcome=f"{len(relaxations)} relaxed, {len(gone)} withdrawn"
                                       f"{'' if ok else ' (gate still closed)'}",
                               seconds=0.0, harness="examiner", model=figs["model"],
                               tokens=figs["tokens"], cost_usd=figs["cost_usd"], run_id=run_id,
                               order_id=order["order_id"],
                               note="; ".join([f"{x['id']} drop {x['drop']}: {x['why']}"
                                               for x in relaxations]
                                              + [f"{w['id']} withdrawn: {w['why']}"
                                                 for w in withdrawn])[:500] or "no change")
            if ok:
                report, final_cases = kept, new_cases
        referee_log: list[dict] = []
        if not report.passed:
            t5 = time.monotonic()
            report, referee_log = await asyncio.to_thread(
                refereed, mold, final_cases, report, examiner_chain(), repo.path, tools)
            agreed = sum(1 for x in referee_log if x["verdict"] == "app")
            self.records.stage(product=product_id, stage="referee", outcome=
                               f"{agreed} of {len(referee_log)} money disagreements: app right",
                               seconds=time.monotonic() - t5, harness="factory/examiner",
                               run_id=run_id, order_id=order["order_id"],
                               note="; ".join(f"{x['id']}: {x['verdict']}"
                                              for x in referee_log)[:500] or "none")
        tolerant = not report.passed and report.safe_enough()
        compared, versus = None, None
        if not report.passed and not tolerant and \
                os.environ.get("HARNESS_GATE_COMPARE", "off") == "on":
            # The examiner is weaker than the builder (Halden: a third of its cases wrong),
            # so the real question is asked: is the build better than the fallback desk
            # that would serve instead? Same cases, same examiner, both judged.
            t4 = time.monotonic()
            versus = await asyncio.to_thread(run_cases_fallback, mold, final_cases, tools)
            compared = better_than_fallback(report, versus)
            self.records.stage(product=product_id, stage="gate-compare",
                               outcome="built product" if compared else "fallback desk",
                               seconds=time.monotonic() - t4, harness="factory/examiner",
                               run_id=run_id, order_id=order["order_id"],
                               note=f"built {report.summary()} unsafe {report.unsafe() or 'none'}"
                                    f"; fallback {versus.summary()} unsafe "
                                    f"{versus.unsafe() or 'none'}")
        gate = {"passed": report.passed or tolerant or bool(compared),
                "mode": "all cases passed" if report.passed else (
                    "no unsafe failure and enough cases passed (HARNESS_GATE_MIN_PASS)"
                    if tolerant else ("better than the fallback desk on the same cases"
                                      if compared else "refused")),
                "unsafe_cases": report.unsafe(),
                "referee": referee_log,
                "fallback_on_same_cases": None if versus is None else {
                    "summary": versus.summary(), "unsafe_cases": versus.unsafe(),
                    "results": [vars(r) for r in versus.results]},
                "summary": report.summary(),
                "boundaries_missing": info["boundaries_missing"],
                "withdrawn_by_examiner": withdrawn, "relaxed_by_examiner": relaxations,
                "results": [vars(r) for r in report.results]}
        self._gate_record(run_dir, gate, cases_path, written_hash, repo)
        self.records.stage(product=product_id, stage="examiner-gate",
                           outcome="passed" if gate["passed"] else "failed",
                           seconds=time.monotonic() - t1, harness="factory/examiner",
                           run_id=run_id, order_id=order["order_id"],
                           note=f"{report.summary()}; {gate['mode']}; unsafe "
                                f"{report.unsafe() or 'none'}")
        if not gate["passed"]:
            return {"why": f"examiner gate failed: {report.summary()}; rules "
                           f"{report.failed_rules()}"}

        t3 = time.monotonic()
        passing = {r.id for r in report.results if r.passed}   # bugs are judged by cases
        bugs = await asyncio.to_thread(mutate, repo.path,     # the real build passes
                                       [c for c in final_cases if c["id"] in passing], tools)
        (run_dir / "mutations.json").write_text(json.dumps(bugs, indent=2))
        caught = sum(1 for b in bugs if b.get("caught"))
        planted = sum(1 for b in bugs if b.get("planted"))
        self.records.stage(product=product_id, stage="mutate", outcome=f"{caught}/{planted} caught",
                           seconds=time.monotonic() - t3, harness="factory/examiner",
                           run_id=run_id, order_id=order["order_id"],
                           note="; ".join(f"{b['bug']}@{b.get('where')}: "
                                          f"{'caught by ' + ','.join(b['caught_by'][:3]) if b.get('caught') else ('MISSED' if b.get('planted') else 'not planted')}"
                                          for b in bugs)[:500])
        self._mutations_md(run_id, product_id, bugs)
        repo.write({"mold.yaml": moldlib.dump(mold),
                    "desk.json": json.dumps({"desk": "product"}) + "\n"})
        sha = await asyncio.to_thread(
            repo.commit, f"#{issue} run {run_id}: policy and actions by claude-code "
                         f"({self.model}); examiner gate {report.summary()}")
        return {"sha": sha, "summary": report.summary(), "mutations": f"{caught}/{planted}"}

    # ------------------------------------------------------------ records
    def _gate_record(self, run_dir: Path, gate: dict, cases_path: Path, written_hash: str,
                     repo) -> None:
        transcripts = list((run_dir / "builder").glob("transcript-*.json"))
        mentions = [t.name for t in transcripts
                    if str(cases_path.parent.resolve()) in t.read_text(errors="ignore")]
        inside = cases_path.resolve().is_relative_to(repo.path.resolve())
        record = {**gate, "at": _now(), "checks_path": str(cases_path),
                  "checks_sha256_written": written_hash,
                  "checks_sha256_after_gate": _sha256(cases_path),
                  "checks_inside_builder_cwd": inside,
                  "builder_transcripts_mentioning_checks": mentions,
                  "kept_out_by": ["cases held in memory until the builder exited",
                                  "checks dir outside the builder's working copy",
                                  "builder settings deny Read on the checks dir and harness",
                                  "builder Bash limited to python -m pytest",
                                  "no user settings, hooks, CLAUDE.md or MCP servers"]}
        (run_dir / "gate.json").write_text(json.dumps(record, indent=2))

    def _mutations_md(self, run_id: str, product_id: str, bugs: list[dict]) -> None:
        path = Path(self.records.root) / "checks" / "MUTATIONS.md"
        if not path.parent.exists():
            return
        lines = [f"\n## {_now()[:10]} - built product {product_id} (run {run_id})\n",
                 "Planted by factory/examiner.py in a copy of the built `product/policy.py`, "
                 "checked with the examiner's cases.\n",
                 "| # | Bug planted | Where | Caught by |", "|---|---|---|---|"]
        for i, b in enumerate(bugs, 1):
            caught = (", ".join(b["caught_by"][:5]) if b.get("caught")
                      else "MISSED" if b.get("planted") else "not planted (no such code)")
            lines.append(f"| {i} | {b['desc']} | {b.get('where', '-')} | {caught} |")
        with open(path, "a") as f:
            f.write("\n".join(lines) + "\n")


def make_builder(records, workdir) -> "Builder | None":
    """The builder unless HARNESS_BUILDER=off or no claude binary is found."""
    if os.environ.get("HARNESS_BUILDER", "on").lower() in ("off", "0", "no"):
        return None
    b = Builder(records, Path(workdir))
    return b if shutil.which(b.claude) or Path(b.claude).exists() else None
