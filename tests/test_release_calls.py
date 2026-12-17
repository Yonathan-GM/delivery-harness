"""mark_build_complete and report_change_live arguments (docs/simhours-factory-guide.md);
report_change_live right after the switch, a refusal recorded (not raised), order -> report
time in the ledger; a hung call is retried within seconds."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from apps.kit.world import WorldRefused
from factory.mcp import RELEASE_TIMEOUT_S, FactoryWorld, check_sha, release_record
from factory.orders import Factory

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


# ---------------------------------------------------------------- timing and refusals
URL = "https://world.example/mcp"


def fake_factory(client):
    stages = []
    f = SimpleNamespace(world_client=lambda url, token: client,
                        _stage=lambda order, pid, stage, t0, outcome, commit=None, note="", **k:
                        stages.append((stage, outcome, note)),
                        _since_order=Factory._since_order)
    return f, stages


class Refusing:
    def report_change_live(self, *a):
        raise WorldRefused('report_change_live: {"code": "run_ended"}')


class Ok:
    def report_change_live(self, *a):
        return {"ok": True}


def test_a_refused_report_is_recorded_not_raised():
    f, stages = fake_factory(Refusing())
    order = {"order_id": "c1", "_t_received": time.monotonic() - 3}
    ok = asyncio.run(Factory._report_change_live(f, order, "p", {"mcp_url": URL}, "1.1.0",
                                                 "a" * 40))
    assert ok is False
    (stage, outcome, note), = stages
    assert (stage, outcome) == ("report_change_live", "failed")
    assert "run_ended" in note and "order -> report 3." in note


def test_report_time_from_order_is_in_the_ledger():
    f, stages = fake_factory(Ok())
    order = {"order_id": "c1", "_t_received": time.monotonic() - 1.5}
    assert asyncio.run(Factory._report_change_live(f, order, "p", {"mcp_url": URL}, "1.1.0",
                                                   "b" * 40))
    assert stages[0][:2] == ("report_change_live", "ok") and "order -> report 1." in stages[0][2]


def test_release_calls_give_up_on_a_hung_attempt_quickly():
    assert RELEASE_TIMEOUT_S <= 10
