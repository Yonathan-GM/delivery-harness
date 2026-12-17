"""Generic discovery on Brindle Bowl (an unseen client): routed by role, suggested
questions first, deflections followed, under 50 questions, mold checked by code."""
import json

from apps.kit import mold as moldlib
from apps.kit.reader import ModelChain
from factory.generic_discovery import MAX_QUESTIONS, GenericDiscovery, numbers_in, route
from tests.fakeclient.clients import FactoryClient, FakeChain
from tests.fakeclient.world import PEOPLE, FakeClientWorld


def discovery(tmp_path, chain, world=None):
    world = world or FakeClientWorld()
    return world, GenericDiscovery(
        client=FactoryClient(world), conversations=tmp_path / "conv" / "run1.jsonl",
        run_dir=tmp_path / "work" / "run1", run_id="run1", order_id="o1",
        product="brindle-bowl-1", client_name="Brindle Bowl",
        request_text="Build a support desk", tools=world.tools_list("factory"), chain=chain)


def test_routing_by_role():
    assert route("finance", PEOPLE)[0] == "dana"
    assert route("operations", PEOPLE)[0] == "priya"
    assert route("technical", PEOPLE)[0] == "leo"
    assert route("care", PEOPLE)[0] == "marta"


def test_code_only_discovery_finds_the_unstated_rules(tmp_path):
    world, d = discovery(tmp_path, ModelChain([]))
    s = d.run()
    asked = world.questions
    assert 0 < len(asked) <= MAX_QUESTIONS and s["asked"] == len(asked)
    # suggested questions first, each to its own person
    assert [p for p, _ in asked[:4]] == ["marta", "dana", "priya", "leo"]
    rows = [json.loads(x) for x in (tmp_path / "conv" / "run1.jsonl").read_text().splitlines()]
    kinds = {r["kind"] for r in rows}
    assert {"view", "policy_read", "samples", "areas", "ask_person"} <= kinds
    # Dana's limit (not on the policy page) and the channel reach the mold
    mold = s["mold"]
    assert mold["approval"]["limit_cents"] == 6000 and mold["approval"]["channel"] == "refunds"
    assert mold["approval"]["status"] == "confirmed"
    assert any("allerg" in r["text"].lower() for r in mold["rules"])       # Priya's B4
    assert any(d["kind"] == "schedule.packing_report" for d in mold["deliveries"])
    assert all(r["sources"] for r in mold["rules"])
    moldlib.validate(mold)
    assert (tmp_path / "work" / "run1" / "policy" / "care-policy.txt").exists()
    assert (tmp_path / "work" / "run1" / "samples" / "orders_search.json").exists()


def test_deflections_are_followed_to_the_named_person(tmp_path):
    world, d = discovery(tmp_path, ModelChain([]))
    d.run()
    rows = [json.loads(x) for x in (tmp_path / "conv" / "run1.jsonl").read_text().splitlines()]
    followed = [r for r in rows if r.get("via")]
    assert followed, "a deflection should be followed"
    # Marta says approvals are Dana's area: the question goes to Dana next
    named = [r for r in followed if r["via"] == "named by marta"]
    assert all(r["persona"] == "dana" for r in named)


DRAFT = {
    "constants": {
        "full_refund_days": {"value": 2, "unit": "days", "sources": ["policy:care-policy"]},
        "late_credit_bp": {"value": 5000, "unit": "basis points",
                           "sources": ["policy:care-policy"]},
        "made_up_fee_cents": {"value": 999, "unit": "cents", "sources": ["policy:care-policy"]},
        "no_source": {"value": 1, "unit": "days", "sources": ["q:nowhere"]},
        "float_money": {"value": 12.5, "unit": "cents", "sources": ["policy:care-policy"]},
    },
    "approval": {"limit_cents": 6000, "channel": "refunds", "sources": ["q:suggested-dana-1"]},
    "rules": [{"id": "B1", "area": "damaged", "text": "2 days full refund",
               "sources": ["policy:care-policy"]},
              {"id": "X", "area": "made up", "text": "free cake", "sources": []}],
    "facts": {"intent": {"type": "enum", "values": ["damaged_box", "skip"]},
              "amount_wanted": {"type": "money"}},
    "deliveries": [{"kind": "schedule.packing_report", "does": "count boxes",
                    "sources": ["q:suggested-priya-1"]}],
    "actions": {"refund": {"tool": "payments_refund", "money": True},
                "fly": {"tool": "teleport_customer"}},
}


def test_model_draft_is_checked_against_its_sources(tmp_path):
    chain = FakeChain({"mold": DRAFT})
    world, d = discovery(tmp_path, chain)
    mold = d.run()["mold"]
    c = mold["constants"]
    assert c["full_refund_days"]["status"] == "confirmed"
    assert c["late_credit_bp"]["status"] == "confirmed"           # 50% on the page
    assert c["made_up_fee_cents"]["status"] == "unverified"       # 999 is nowhere
    assert "no_source" not in c and "float_money" not in c
    assert [r["id"] for r in mold["rules"]] == ["B1"]
    assert {x.get("rule") for x in mold["dropped"]} >= {"free cake"}
    assert set(mold["facts"]) == {"intent"}                       # no money fact
    assert set(mold["actions"]) == {"refund"}                     # only real tools
    assert mold["approval"]["limit_cents"] == 6000
    assert chain.calls and any(x["subject"] == "mold" for x in chain.calls)


def test_no_limit_heard_means_every_refund_waits(tmp_path):
    chain = FakeChain({"mold": {**DRAFT, "approval": {}}})
    world, d = discovery(tmp_path, chain)
    mold = d.run()["mold"]
    assert mold["approval"]["limit_cents"] is None and mold["approval"]["status"] == "default"
    assert "safe side" in mold["approval"]["reason"]
    assert moldlib.approval_limit(moldlib.config(mold)) is None


def test_numbers_in_reads_dollars_and_percents():
    assert {"60", "6000"} <= numbers_in("above $60 needs approval")
    assert "5000" in numbers_in("store credit of 50% of the box")
