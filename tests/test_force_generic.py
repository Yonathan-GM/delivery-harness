"""HARNESS_FORCE_GENERIC=1: Halden goes the unseen-client way (generic discovery, kit
desk or fallback); without it Halden keeps its hand-built path."""
import os

os.environ.setdefault("SIMHOURS_SECRET", "test-secret")
os.environ.setdefault("SIMHOURS_SIGNING_SECRET", "test-secret")
os.environ["HARNESS_ALLOW_HTTP_WORLD"] = "1"

from factory.gate import Gate  # noqa: E402
from factory.orders import is_halden  # noqa: E402
from tests.test_factory_run import Run  # noqa: E402

HALDEN = {"client_name": "Halden Trail", "request_text": "Refund desk for Halden Trail."}


def test_switch_off_keeps_halden_hand_built(monkeypatch):
    monkeypatch.delenv("HARNESS_FORCE_GENERIC", raising=False)
    assert is_halden(HALDEN)
    monkeypatch.setenv("HARNESS_FORCE_GENERIC", "0")
    assert is_halden(HALDEN)
    monkeypatch.setenv("HARNESS_FORCE_GENERIC", "1")
    assert not is_halden(HALDEN)


def test_forced_generic_halden_runs_the_kit_path(tmp_path, monkeypatch):
    for k in ("HARNESS_GITHUB_TOKEN", "HARNESS_GITHUB_OWNER", "SIMHOURS_GIT_REMOTE",
              "SIMHOURS_MODEL_OPENAI_BASE_URL", "SIMHOURS_MODEL_API_KEY", "READER_API_KEY",
              "READER_FALLBACK_API_KEY", "READER_GATEWAY_API_KEY", "READER_CHAIN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HARNESS_FORCE_GENERIC", "1")
    monkeypatch.setenv("READER", "keyword")
    run = Run(tmp_path, gate=Gate(checks_cmd=["true"], allow_dirty=True))
    try:
        pid = run.submit(order_id="fg-1", run_id="fg-run", kind="new_product", world=run.world_arg(),
                         virtual_now="2026-12-14T08:00:00Z", **HALDEN)["product_id"]
        st = run.wait_state("fg-1")
        assert st["release"] == "1.0.0"
        rows = {r["stage"]: r for r in run.records.ledger()}
        assert "HARNESS_FORCE_GENERIC=1" in rows["analyse"]["note"]
        assert rows["discover"]["harness"] == "factory/generic_discovery"
        assert rows["fallback"]["outcome"] == "used"           # no builder in this test
        assert rows["world_tools"]["note"].endswith("not checked (not Halden)")
        live = [d for d in run.store.deployments(pid) if d["live"]]
        assert live and live[0]["policy_version"].startswith("kit:")
        [(name, args)] = [c for c in run.factory_calls if c[0] == "mark_build_complete"]
        assert args["release"]["product_id"] == pid
        r = run.deliver(pid, "ticket.created", {"ticket_id": "T-E1"}, "2026-12-14T09:00:00Z")
        assert r["served_by_version"] == "1.0.0"
        assert run.world.money() == []          # no model, no rules: nothing moves on a guess
    finally:
        run.close()
