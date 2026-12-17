"""The harness's own records: ledger/ledger.jsonl (every stage run) and
RELEASES.md (every release). Only measured figures are written; tokens and
cost stay null when no model was used.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

from . import REPO

# Paths the factory itself writes during a run. The gate's clean-tree check
# ignores them; any other uncommitted change blocks a release.
# Written by runs, not code: never a reason for the gate to refuse a release.
RECORD_PATHS = ("RELEASES.md", "ledger/", "deliveries/", "conversations/", "mold/",
                "docs/world-samples/", "checks/MUTATIONS.md")

RELEASES_HEADER = (
    "# Releases\n\n"
    "Written by the factory (factory/records.py) at each release.\n\n"
    "| Product | Version | Policy | Commit | Released at (UTC) | Virtual time | Run | Order | Kind "
    "| Repo |\n"
    "|---|---|---|---|---|---|---|---|---|---|\n")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Records:
    def __init__(self, root: str | Path | None = None):
        self.root = Path(root or os.environ.get("HARNESS_RECORDS_DIR") or REPO)
        self._lock = threading.Lock()

    @property
    def ledger_path(self) -> Path:
        return self.root / "ledger" / "ledger.jsonl"

    @property
    def releases_path(self) -> Path:
        return self.root / "RELEASES.md"

    def stage(self, *, product: str, stage: str, outcome: str, seconds: float,
              commit: str | None = None, harness: str = "factory", model: str | None = None,
              tokens: int | None = None, cost_usd: float | None = None,
              run_id: str | None = None, order_id: str | None = None, note: str = "") -> dict:
        row = {"ts": _now(), "run_id": run_id, "order_id": order_id, "product": product,
               "stage": stage, "harness": harness, "model": model, "tokens": tokens,
               "cost_usd": cost_usd, "seconds": round(seconds, 3), "outcome": outcome,
               "commit": commit, "note": note}
        with self._lock:
            self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.ledger_path, "a") as f:
                f.write(json.dumps(row) + "\n")
        return row

    def release(self, *, product: str, version: str, policy: str, commit: str,
                virtual_now: str | None, run_id: str | None, order_id: str, kind: str,
                repo: str = "") -> None:
        """repo: where the commit lives (the product repo; empty = the harness repo)."""
        line = (f"| {product} | {version} | {policy} | {commit} | {_now()} | {virtual_now or ''} "
                f"| {run_id or ''} | {order_id} | {kind} | {repo} |\n")
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True)
            new = not self.releases_path.exists()
            with open(self.releases_path, "a") as f:
                if new:
                    f.write(RELEASES_HEADER)
                f.write(line)

    def ledger(self) -> list[dict]:
        if not self.ledger_path.exists():
            return []
        return [json.loads(ln) for ln in self.ledger_path.read_text().splitlines() if ln.strip()]
