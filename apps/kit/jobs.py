"""The kit's default handlers for scheduled jobs (schedule.<job>), used when a
product's policy has no run_job. Each returns a Decision; the kit runs it once
per job + period (idempotency keys carry both).

Unknown jobs: a note to the team that the job arrived and was not handled
automatically (never silently dropped).
"""
from __future__ import annotations

from .models import Action, Decision

HANDLERS: dict = {}


def handler(name: str):
    def register(fn):
        HANDLERS[name] = fn
        return fn
    return register


def run_job(job: str, ctx: dict, cfg: dict, desk=None) -> Decision:
    fn = HANDLERS.get(job)
    if fn is not None:
        return fn(ctx, cfg, desk)
    channel = cfg.get("jobs_channel") or cfg.get("approval_channel") or "approvals"
    text = (f"Scheduled job {job} for {ctx['payload'].get('week') or ctx['today']} arrived; "
            "no automatic handler, please run it by hand.")
    return Decision(actions=[Action("post", params={"channel": channel, "text": text})],
                    summary=f"job {job}: no handler; team told in {channel}")
