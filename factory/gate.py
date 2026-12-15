"""The release gate: a clean tree (so the release commit is the running code)
and the client-rule checks passing.

- Uncommitted changes fail the gate, except the factory's own record files
  (records.RECORD_PATHS). HARNESS_ALLOW_DIRTY=1 overrides this; tests only.
- The checks run as a subprocess (default: python -m pytest -q checks).
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import REPO
from .records import RECORD_PATHS


@dataclass
class GateResult:
    passed: bool
    note: str
    seconds: float
    summary: str = ""


def commit_sha(repo: str | Path = REPO) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True, check=True).stdout.strip()


def _is_record(path: str) -> bool:
    return any(path == p or (p.endswith("/") and path.startswith(p)) for p in RECORD_PATHS)


class Gate:
    def __init__(self, repo: str | Path = REPO, checks_cmd: list[str] | None = None,
                 allow_dirty: bool | None = None, timeout: float = 900):
        self.repo = Path(repo)
        self.checks_cmd = checks_cmd or [sys.executable, "-m", "pytest", "-q", "checks"]
        self.allow_dirty = (os.environ.get("HARNESS_ALLOW_DIRTY") == "1"
                            if allow_dirty is None else allow_dirty)
        self.timeout = timeout

    def dirty_paths(self) -> list[str]:
        """Uncommitted paths (tracked or untracked), minus the factory's records."""
        out = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"],
                             cwd=self.repo, capture_output=True, text=True, check=True).stdout
        paths: list[str] = []
        for line in out.splitlines():
            if len(line) < 4:
                continue
            for p in line[3:].split(" -> "):  # renames list old and new
                p = p.strip().strip('"')
                if p and not _is_record(p) and p not in paths:
                    paths.append(p)
        return paths

    def run(self) -> GateResult:
        t0 = time.monotonic()
        dirty = self.dirty_paths()
        if dirty and not self.allow_dirty:
            shown = ", ".join(dirty[:5]) + (" ..." if len(dirty) > 5 else "")
            return GateResult(False, f"uncommitted changes; commit before releasing ({shown})",
                              time.monotonic() - t0)
        proc = subprocess.run(self.checks_cmd, cwd=self.repo, capture_output=True, text=True,
                              timeout=self.timeout)
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        summary = lines[-1].strip() if lines else ""
        passed = proc.returncode == 0
        note = f"checks {'passed' if passed else 'failed'}: {summary}"
        if dirty:
            note += " (dirty tree allowed by HARNESS_ALLOW_DIRTY)"
        return GateResult(passed, note, time.monotonic() - t0, summary)
