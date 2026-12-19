"""Generic discovery on Brindle Bowl (an unseen client): routed by role, suggested
questions first, deflections followed, under 50 questions, mold checked by code."""
import json

from apps.kit import mold as moldlib
from apps.kit.reader import ModelChain
from factory.generic_discovery import MAX_QUESTIONS, GenericDiscovery, numbers_in, route
from tests.fakeclient.clients import FactoryClient, FakeChain
from tests.fakeclient.world import PEOPLE, SERVICE_TOOLS, FakeClientWorld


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
    named = {k for k, a in mold["actions"].items() if "world tool" not in a.get("describe", "")}
    assert named == {"refund"}                                    # only real tools
    tools = {t["name"] for t in SERVICE_TOOLS}
    assert {a["tool"] for a in mold["actions"].values()} <= tools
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


# ---------------------------------------------------------------- targeted questions
class RulesClient:
    """A client with numbered rules on its page, people who say what they own only
    through "Ask me about ..." pointers, and exact answers to rule-id questions
    (the pattern seen in Halden run 01a27e26; names and rules here are invented)."""
    PAGE = ("A1 Window. Unused goods returned within 30 days get a full refund.\n"
            "A2 Fee. A $6 label fee is deducted once per return.\n"
            "A3 Person. More than 2 returns by one customer in the last 60 days go to a person.")
    PEOPLE = [{"id": "olga", "display_name": "Olga Berg · Owner", "role": "owner",
               "suggested_questions": ["What matters most?"]},
              {"id": "finn", "display_name": "Finn Holt · Finance", "role": "finance",
               "suggested_questions": []},
              {"id": "una", "display_name": "Una Park · Support lead", "role": "support-lead",
               "suggested_questions": []}]
    EXACT = {"A1": "A1 Window. Unused goods returned within 30 days (day 30 inside) get a full "
                   "refund.",
             "A2": "A2 Fee. A $6 label fee once per return; none when it is our error.",
             "A3": "A3 Person. More than 2 returns in the last 60 days, counting this one."}
    OWNS = {"finn": {"A2"}, "una": {"A1", "A3"}}

    def __init__(self):
        self.asked: list[tuple[str, str]] = []

    def view(self):
        return {"brief": "Returns desk for a shop.", "people": self.PEOPLE}

    def call(self, tool, args=None):
        if tool == "policy_list":
            return {"pages": [{"id": "returns"}]}
        if tool == "policy_read":
            return {"page": {"title": "Returns", "text": self.PAGE}}
        raise AssertionError(tool)

    def ask_person(self, persona, question):
        self.asked.append((persona, question))
        for rid, exact in self.EXACT.items():
            if f"rule {rid}" in question or f"For {rid}" in question:
                if rid in self.OWNS.get(persona, set()):
                    return {"answer": exact}
                return {"answer": "Ask me about fees and refunds and I'll give you the exact "
                                  "rule." if persona == "finn" else
                        "Ask me about return windows and hand-offs."}
        if "own" in question:
            return {"answer": {"finn": "Ask me about fees and refunds and I'll give you the "
                                       "exact rule.",
                               "una": "Ask me about return windows and hand-offs.",
                               "olga": "I want routine tickets closed."}[persona]}
        return {"answer": "I want routine tickets closed."}


def test_questions_are_targeted_owner_first_then_rule_by_rule(tmp_path):
    client = RulesClient()
    d = GenericDiscovery(client=client, conversations=tmp_path / "c.jsonl",
                         run_dir=tmp_path / "w", run_id="r", order_id="o", product="p",
                         client_name="Shop", chain=ModelChain([]))
    d.run()
    asked = client.asked
    assert len(asked) <= MAX_QUESTIONS
    # suggested first, then "what do you own" to every person
    assert asked[0] == ("olga", "What matters most?")
    assert [p for p, q in asked[1:4]] == ["olga", "finn", "una"] and \
        all("own" in q for _, q in asked[1:4])
    # each rule's exact text is asked of the person whose scope covers it, first time
    first_asked = {}
    for p, q in asked:
        if "What exactly does your rule" in q:
            first_asked.setdefault(q.split("rule ")[1][:2], p)
    assert first_asked == {"A1": "una", "A2": "finn", "A3": "una"}
    # a real answer is not asked again of someone else
    assert sum("What exactly does your rule A3" in q for _, q in asked) == 1
    # one question about each rule's number at its edge (count, money, days)
    edge = [q for _, q in asked if q.startswith("For A")]
    assert any("A3" in q and "count toward the 2" in q for q in edge)
    assert any("A2" in q and "$6" in q for q in edge)
    assert any("A1" in q and "day 30 itself" in q for q in edge)
    # no checklist questions about a single ticket
    assert not any(q.lower().startswith(("is the ", "does the ", "was the ")) for _, q in asked)


def test_topics_tools_and_jobs_get_specific_questions_no_checklist(tmp_path):
    """Larkspur run 1: 35 checklist questions got filler. Now: one question per topic a
    person points to, one per world action, one per scheduled job; every world tool
    family and the job end up in the mold."""
    from factory.generic_discovery import topics_in
    assert topics_in("Ask me about the kitchen, cutoffs or what goes in a box.") == \
        ["kitchen", "cutoffs", "what goes in a box"]
    world, d = discovery(tmp_path, None)
    out = d.run()
    rows = [r for r in d.log_rows if r.get("kind") == "ask_person"]
    topic = [r for r in rows if r["area"] == "topic"]
    assert {r["persona"] for r in topic} == {"priya"} and len(topic) == 3
    assert any("allerg" in r["question"].lower() and not r["deflected"] for r in topic)
    tools = {r["question_id"] for r in rows if r["area"] == "action"}
    assert {"tool-subscription_skip", "tool-payments_refund"} <= tools
    assert not [r for r in rows if r["area"] not in
                ("suggested", "ownership", "rule", "rule-number", "topic", "action", "job",
                 "amount")]
    mold = out["mold"]
    assert {a["tool"] for a in mold["actions"].values()} >= {
        "subscription_skip", "subscription_pause", "payments_refund"}
    assert out["asked"] <= MAX_QUESTIONS


def test_money_owner_is_asked_how_each_amount_is_calculated(tmp_path):
    """User decision after Larkspur run 2: a refund amount never comes from the
    customer's text. Discovery asks the money owner, per money action, how the amount is
    calculated and keeps the answer as a constant with its source."""
    from factory.generic_discovery import amount_constants
    world, d = discovery(tmp_path, None)
    out = d.run()
    rows = [r for r in d.log_rows if r.get("kind") == "ask_person" and r["area"] == "amount"]
    assert {r["question_id"] for r in rows} == {"amount-payments_refund",
                                                "amount-payments_issue_credit"}
    assert {r["persona"] for r in rows if not r["deflected"]} == {"dana"}
    consts = out["mold"]["constants"]
    late = {k: v for k, v in consts.items() if k.endswith("late_box")}
    assert late and all(v["value"] == 500 and v["unit"] == "cents"
                        and v["sources"][0].startswith("q:amount-") for v in late.values())
    # an answer without a number is kept as how the amount is calculated
    assert amount_constants("payments_refund", "amount-payments_refund",
                            "At the meal price on the order line.") == {
        "refund_amount_rule": {"value": "At the meal price on the order line.", "unit": "text",
                               "quote": "At the meal price on the order line.",
                               "sources": ["q:amount-payments_refund"], "status": "confirmed",
                               "reason": "stated in q:amount-payments_refund"}}


def test_kit_refuses_an_amount_only_the_customer_named(tmp_path):
    from apps.kit.product import grounded_amounts
    world = {"orders_get": {"lines": [{"paid": 4500, "remaining": 4500}]}}
    ok = grounded_amounts(world, {"credit_percent": 50, "late_credit": 500})
    assert {4500, 2250, 500} <= ok and 1250 not in ok
