"""Model cost for the ledger: only from factory/prices.json (or HARNESS_PRICES_FILE)
or from what a tool reports itself (claude -p's total_cost_usd). Unknown -> None."""
from __future__ import annotations

import json
import os
from pathlib import Path

from . import REPO


def _prices() -> dict:
    path = Path(os.environ.get("HARNESS_PRICES_FILE") or REPO / "factory" / "prices.json")
    try:
        return json.loads(path.read_text()).get("models") or {}
    except (OSError, ValueError):
        return {}


def cost_usd(model: str, prompt_tokens: int | None, completion_tokens: int | None) -> float | None:
    p = _prices().get(model) or {}
    pin, pout = p.get("input_per_mtok"), p.get("output_per_mtok")
    if pin is None or pout is None or prompt_tokens is None or completion_tokens is None:
        return None
    return round((prompt_tokens * pin + completion_tokens * pout) / 1_000_000, 6)


def chain_figures(calls: list[dict]) -> dict:
    """Ledger figures from ModelChain.calls: model(s), total tokens, cost (None if
    any call's cost is unknown)."""
    models = sorted({c["model"] for c in calls})
    tokens = sum((c.get("prompt_tokens") or 0) + (c.get("completion_tokens") or 0) for c in calls)
    costs = [cost_usd(c["model"], c.get("prompt_tokens"), c.get("completion_tokens"))
             for c in calls if c.get("prompt_tokens") is not None]
    cost = round(sum(costs), 6) if costs and all(c is not None for c in costs) else None
    return {"model": ",".join(models) or None, "tokens": tokens if calls else None,
            "cost_usd": cost, "calls": len(calls)}
