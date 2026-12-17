"""The factory's calls to the world (factory token), on the shared McpClient.

Release calls follow docs/simhours-factory-guide.md:
- mark_build_complete {order_id, release: {product_id, version, repo_url, commit_sha,
  notes}}: product_id always set (else it defaults to the order_id), commit_sha 7-64
  hex, repo_url only when it is https://, and never webhook_url or endpoints (we are
  on the relay).
- report_change_live {order_id (the change order's), version, commit_sha}.
"""
from __future__ import annotations

import re

from apps.halden.world import McpClient, RetryingWorld

SHA = re.compile(r"^[0-9a-f]{7,64}$")
VERSION = re.compile(r"^\d+\.\d+\.\d+$")


def check_sha(commit_sha: str) -> str:
    sha = str(commit_sha or "").strip().lower()
    if not SHA.match(sha):
        raise ValueError(f"commit_sha must be 7-64 hex characters, got {commit_sha!r}")
    return sha


def release_record(product_id: str, version: str, commit_sha: str, repo_url: str = "",
                   notes: str = "") -> dict:
    """The release object for mark_build_complete (the only place its shape lives)."""
    if not product_id:
        raise ValueError("release needs product_id (it would default to the order_id)")
    if not VERSION.match(str(version)):
        raise ValueError(f"version must look like 1.0.0, got {version!r}")
    release = {"product_id": str(product_id), "version": str(version),
               "commit_sha": check_sha(commit_sha)}
    if str(repo_url).startswith("https://"):
        release["repo_url"] = str(repo_url)
    if notes:
        release["notes"] = str(notes)[:2000]
    return release


# Release calls are time-critical (the run can end minutes after a change): a call
# that hangs is given up after RELEASE_TIMEOUT_S and retried (idempotent by order_id).
RELEASE_TIMEOUT_S = 8.0


class FactoryWorld:
    def __init__(self, mcp_url: str, factory_token: str, timeout: float = RELEASE_TIMEOUT_S):
        self._mcp = McpClient(mcp_url, factory_token, timeout=timeout,
                              client_name="trp2-factory")

    def list_tools(self) -> list[dict]:
        return self._mcp.list_tools()

    def call(self, tool: str, args: dict | None = None):
        """Any other tool the factory token may call (policy pages, practice reads)."""
        return self._mcp.call_tool(tool, dict(args or {}))

    def view(self) -> dict:
        return self._mcp.call_tool("view", {})

    def ask_person(self, persona_id: str, question: str) -> dict:
        return self._mcp.call_tool("ask_person", {"persona_id": persona_id,
                                                  "question": question[:500]})

    def mark_build_complete(self, order_id: str, release: dict) -> dict:
        release = release_record(release.get("product_id"), release.get("version"),
                                 release.get("commit_sha"), release.get("repo_url", ""),
                                 release.get("notes", ""))
        return self._mcp.call_tool("mark_build_complete", {"order_id": order_id,
                                                           "release": release})

    def report_change_live(self, order_id: str, version: str, commit_sha: str) -> dict:
        if not VERSION.match(str(version)):
            raise ValueError(f"version must look like 1.1.0, got {version!r}")
        return self._mcp.call_tool("report_change_live", {"order_id": order_id,
                                                          "version": version,
                                                          "commit_sha": check_sha(commit_sha)})


def factory_world(mcp_url: str, factory_token: str):
    """FactoryWorld with retries on 503 (Sim Hours keys these by order_id)."""
    return RetryingWorld(FactoryWorld(mcp_url, factory_token))
