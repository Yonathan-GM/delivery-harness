"""mark_build_complete and report_change_live arguments (docs/simhours-factory-guide.md)."""
import pytest

from factory.mcp import FactoryWorld, check_sha, release_record

SHA = "0123456789abcdef0123456789abcdef01234567"


class Recorder:
    def __init__(self):
        self.calls = []

    def call_tool(self, tool, args):
        self.calls.append((tool, args))
        return {"ok": True}


def world():
    w = FactoryWorld("https://simhours.example/api/mcp/runs/r", "factory-token")
    w._mcp = Recorder()
    return w


def test_mark_build_complete_sends_exactly_the_release_fields():
    w = world()
    w.mark_build_complete("ord-1", {"product_id": "halden-trail-abc123", "version": "1.0.0",
                                    "repo_url": "https://github.com/me/harness",
                                    "commit_sha": SHA, "notes": "gate passed",
                                    "webhook_url": "https://x/hook",
                                    "endpoints": {"health": "https://x/health"}})
    [(tool, args)] = w._mcp.calls
    assert tool == "mark_build_complete"
    assert args == {"order_id": "ord-1", "release": {
        "product_id": "halden-trail-abc123", "version": "1.0.0",
        "repo_url": "https://github.com/me/harness", "commit_sha": SHA, "notes": "gate passed"}}


def test_release_record_rules():
    assert "repo_url" not in release_record("p", "1.0.0", SHA, repo_url="")
    assert "repo_url" not in release_record("p", "1.0.0", SHA, repo_url="git@github.com:me/x")
    assert release_record("p", "1.0.0", SHA.upper())["commit_sha"] == SHA
    assert release_record("p", "1.0.0", "abc1234")["commit_sha"] == "abc1234"
    with pytest.raises(ValueError, match="product_id"):
        release_record("", "1.0.0", SHA)
    with pytest.raises(ValueError, match="version"):
        release_record("p", "v1", SHA)
    for bad in ("abc12", "g" * 40, "a" * 65, "", None, SHA + "-dirty"):
        with pytest.raises(ValueError, match="commit_sha"):
            check_sha(bad)


def test_report_change_live_sends_the_change_order_version_and_sha():
    w = world()
    w.report_change_live("ord-change-2", "1.1.0", SHA)
    assert w._mcp.calls == [("report_change_live", {"order_id": "ord-change-2",
                                                    "version": "1.1.0", "commit_sha": SHA})]
    with pytest.raises(ValueError):
        w.report_change_live("ord-change-2", "1.1.0", "not-a-sha")
    assert len(w._mcp.calls) == 1  # nothing sent for a bad sha
