"""The factory's calls to the world (factory token), on the shared McpClient."""
from __future__ import annotations

from apps.halden.world import McpClient, RetryingWorld


class FactoryWorld:
    def __init__(self, mcp_url: str, factory_token: str):
        self._mcp = McpClient(mcp_url, factory_token, client_name="trp2-factory")

    def list_tools(self) -> list[dict]:
        return self._mcp.list_tools()

    def view(self) -> dict:
        return self._mcp.call_tool("view", {})

    def ask_person(self, persona_id: str, question: str) -> dict:
        return self._mcp.call_tool("ask_person", {"persona_id": persona_id,
                                                  "question": question[:500]})

    def mark_build_complete(self, order_id: str, release: dict) -> dict:
        return self._mcp.call_tool("mark_build_complete", {"order_id": order_id,
                                                           "release": release})

    def report_change_live(self, order_id: str, version: str, commit_sha: str) -> dict:
        return self._mcp.call_tool("report_change_live", {"order_id": order_id,
                                                          "version": version,
                                                          "commit_sha": commit_sha})


def factory_world(mcp_url: str, factory_token: str):
    """FactoryWorld with retries on 503 (Sim Hours keys these by order_id)."""
    return RetryingWorld(FactoryWorld(mcp_url, factory_token))
