"""Runs each product version as its own process and registers it with the router.

start():  python -m apps.halden, apps.stub (policy_version "stub"), or apps.kit for a
          kit product (policy_version "kit:<desk>:<config>", run from the checkout of
          its product-repo commit in products/<id>/releases/<version>) on a free local port with the version's env,
          wait for GET /health, add it to the router (not live yet).
retire(): after traffic has moved, wait until the router has no request in
          flight to that version, then stop the process and forget it.

The child gets only the variables it needs (no front-door secret, no model
keys) and HALDEN_NO_DOTENV=1 so it does not read the repo's .env.
"""
from __future__ import annotations

import logging
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from . import REPO

log = logging.getLogger("factory.deployer")

PASS_THROUGH = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT", "VIRTUAL_ENV",
                "PYTHONPATH", "READER", "DELIVER_DEADLINE", "SIMHOURS_MODEL_OPENAI_BASE_URL",
                "SIMHOURS_MODEL_API_KEY", "HARNESS_ALLOW_HTTP_WORLD")
PASS_THROUGH_PREFIXES = ("READER_",)     # the whole reader chain config (READER_CHAIN, ...)


STUB_POLICY = "stub"   # deployments with this policy_version run the generic stub product


def app_module(policy_version: str) -> str:
    if policy_version.startswith("kit:"):
        return "apps.kit"
    return "apps.stub" if policy_version == STUB_POLICY else "apps.halden"


def kit_policy(desk: str, config_name: str) -> str:
    """A kit deployment's policy_version: kit:<desk>:<config name>, e.g. kit:fallback:v1."""
    return f"kit:{desk}:{config_name}"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@dataclass
class Running:
    product_id: str
    version: str
    policy_version: str
    port: int
    url: str
    proc: subprocess.Popen
    log_path: Path
    started_at: float = field(default_factory=time.time)
    _log_file: object = None


class DeployError(RuntimeError):
    pass


class Deployer:
    def __init__(self, workdir: str | Path, router, repo: str | Path = REPO,
                 health_timeout: float = 20.0):
        self.workdir = Path(workdir)
        self.router, self.repo, self.health_timeout = router, Path(repo), health_timeout
        self.running: dict[str, dict[str, Running]] = {}
        self._lock = threading.Lock()

    def state_db(self, product_id: str) -> str:
        """The product's state file, shared by all of its versions."""
        path = self.workdir / "products" / product_id / "state.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        return str(path)

    def release_dir(self, product_id: str, version: str) -> Path:
        """Where a kit product version's checkout of its product-repo commit lives."""
        return self.workdir / "products" / product_id / "releases" / version

    def child_env(self, product_id: str, version: str, policy_version: str, mcp_url: str,
                  app_token: str, port: int, extra_env: dict | None = None) -> dict:
        """The env of one app version: only what it needs. READER and the model keys
        (READER_*, SIMHOURS_MODEL_*) reach every version; the front-door secret does not."""
        env = {k: v for k, v in os.environ.items()
               if k in PASS_THROUGH or k.startswith(PASS_THROUGH_PREFIXES)}
        env.update(extra_env or {})
        if app_module(policy_version) == "apps.stub":   # never calls a world
            mcp_url, app_token = "", ""
        env.update({"PORT": str(port), "APP_VERSION": version, "HALDEN_VERSION": version,
                    "HALDEN_POLICY_VERSION": policy_version,
                    "HALDEN_STATE_DB": self.state_db(product_id),
                    "HALDEN_WORLD_MCP_URL": mcp_url or "", "HALDEN_WORLD_TOKEN": app_token or "",
                    "HALDEN_NO_DOTENV": "1", "PYTHONUNBUFFERED": "1"})
        if policy_version.startswith("kit:"):
            _, desk, config_name = (policy_version.split(":", 2) + ["", ""])[:3]
            env.update({"KIT_PRODUCT_DIR": str(self.release_dir(product_id, version)),
                        "KIT_DESK": desk or "product", "KIT_POLICY_VERSION": config_name or "v1",
                        "KIT_VERSION": version, "KIT_STATE_DB": self.state_db(product_id),
                        "KIT_WORLD_MCP_URL": mcp_url or "", "KIT_WORLD_TOKEN": app_token or "",
                        "KIT_NO_DOTENV": "1"})
        return env

    def start(self, product_id: str, version: str, policy_version: str,
              mcp_url: str, app_token: str, extra_env: dict | None = None) -> Running:
        port = free_port()
        module = app_module(policy_version)
        env = self.child_env(product_id, version, policy_version, mcp_url, app_token, port,
                             extra_env)
        log_path = self.workdir / "logs" / f"{product_id}-{version}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_file = open(log_path, "a")
        proc = subprocess.Popen([sys.executable, "-m", module], cwd=self.repo, env=env,
                                stdout=log_file, stderr=subprocess.STDOUT)
        url = f"http://127.0.0.1:{port}"
        run = Running(product_id, version, policy_version, port, url, proc, log_path,
                      _log_file=log_file)
        if not self._wait_healthy(run):
            self._stop(run)
            raise DeployError(f"{product_id} {version} did not become healthy "
                              f"(see {log_path})")
        with self._lock:
            self.running.setdefault(product_id, {})[version] = run
        self.router.add_version(product_id, version, url)
        log.info("started %s %s (policy %s) on %s pid %s", product_id, version, policy_version,
                 url, proc.pid)
        return run

    def _wait_healthy(self, run: Running) -> bool:
        deadline = time.monotonic() + self.health_timeout
        while time.monotonic() < deadline:
            if run.proc.poll() is not None:
                return False
            try:
                with urllib.request.urlopen(f"{run.url}/health", timeout=1) as r:
                    if r.status == 200:
                        return True
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(0.1)
        return False

    def retire(self, product_id: str, version: str, drain_timeout: float = 60.0) -> int:
        """Stop a version that is no longer live once its in-flight requests are
        done (or drain_timeout passes). Returns the in-flight count at stop."""
        deadline = time.monotonic() + drain_timeout
        while self.router.inflight(product_id, version) and time.monotonic() < deadline:
            time.sleep(0.05)
        left = self.router.inflight(product_id, version)
        with self._lock:
            run = self.running.get(product_id, {}).pop(version, None)
        if run:
            self._stop(run)
        self.router.remove_version(product_id, version)
        log.info("retired %s %s (in flight at stop: %d)", product_id, version, left)
        return left

    @staticmethod
    def _stop(run: Running) -> None:
        if run.proc.poll() is None:
            run.proc.terminate()
            try:
                run.proc.wait(5)
            except subprocess.TimeoutExpired:
                run.proc.kill()
                run.proc.wait(5)
        if run._log_file:
            run._log_file.close()

    def stop_all(self) -> None:
        with self._lock:
            runs = [r for versions in self.running.values() for r in versions.values()]
            self.running.clear()
        for r in runs:
            self._stop(r)
