"""Fixes from Halden run 01a27de9 (score 72): in-band world errors (money safety), the
keyword reader, the R3 replacement-first guard, gift credit to the recipient, and the
reader reaching every app version."""
import logging

import pytest

from apps.halden.models import Ticket
from apps.halden.policy import V1
from apps.halden.reader import KeywordReader, describe_reader, get_reader
from apps.halden.service import Desk, UnclearAnswer
from apps.halden.state import State
from apps.halden.world import (FakeWorld, RetryingWorld, ServiceUnavailable, WorldRefused,
                               clear_success, customer_id_for, unwrap)
from tests.test_halden_world_ops import order, ticket
from tests.test_world_samples import deliver, envelope, tools_written, world  # noqa: F401

VNOW = "2026-12-14T09:00:00Z"
UNAVAILABLE = {"error": "service_unavailable", "status": 503}


# ---- fix 3: any answer carrying "error" is a failure --------------------------------------
def test_in_band_503_is_service_unavailable_and_other_errors_are_refusals():
    with pytest.raises(ServiceUnavailable):
        unwrap("helpdesk_set_status", envelope("helpdesk_set_status", UNAVAILABLE))
    with pytest.raises(ServiceUnavailable):
        unwrap("helpdesk_set_status", UNAVAILABLE)                 # no envelope at all
    with pytest.raises(WorldRefused, match="exceeds_remaining"):
        unwrap("payments_refund", envelope("payments_refund", {"error": "exceeds_remaining"}))
    assert unwrap("x", envelope("x", {"error": None, "a": 1}))["a"] == 1  # null error is fine


def test_clear_success():
    assert clear_success({"ok": True})
    assert clear_success({"refund_id": "rf-1", "status": "pending"})
    assert clear_success({"line_id": "L1", "world_status": "ok"})     # the envelope said ok
    for unclear in ({}, {"value": None}, {"ok": False}, {"error": "x", "ok": True},
                    {"refund_id": "rf-1", "status": "failed"}, {"status": "ok"},
                    {"line_id": "L1"}, None, "ok"):
        assert not clear_success(unclear), unclear


def _inband(sw, tool, times=1):
    """The sample world answers `tool` with an in-band 503 `times` times, and replays
    an idempotency key's first answer like the real world."""
    real, seen = sw.answer, {}

    def answer(t, args):
        if t == tool and answer.left:
            answer.left -= 1
            return envelope(t, UNAVAILABLE)
        key = args.get("idempotency_key")
        if key and (t, key) in seen:
            return seen[(t, key)]
        out = real(t, args)
        if key:
            seen[(t, key)] = out
        return out
    answer.left = times
    sw.answer = answer


def test_tk122_in_band_503_on_the_ticket_read_is_retried_not_handed_off(world):  # noqa: F811
    sw, desk = world
    _inband(sw, "helpdesk_get_ticket")
    out = deliver(desk, "TK-102")
    assert out["status"] == "deferred" and "R10" in out["summary"]
    assert "helpdesk_set_status" not in tools_written(sw) or all(
        a["status"] != "with_person" for t, a in sw.writes if t == "helpdesk_set_status")


def _cheap_tent(sw):
    """TK-102's tent at $100: refunded without approval, so the ticket ends solved."""
    line = sw.orders["HO-102"]["order"]["lines"]["L1"]
    line.update(paid=10000, list_price=10000, remaining=10000)


@pytest.mark.parametrize("tool", ["helpdesk_set_status", "payments_refund", "helpdesk_reply",
                                  "payments_label"])
def test_tk137_in_band_503_on_a_write_is_retried_with_the_same_key(world, tool):  # noqa: F811
    sw, desk = world
    _cheap_tent(sw)
    _inband(sw, tool, times=2)
    out = deliver(desk, "TK-102")
    assert out["status"] == "handled", out
    sent = [a for t, a in sw.writes if t == tool]
    assert len(sent) == 1, f"{tool}: {len(sent)} successful calls"
    statuses = [a["status"] for t, a in sw.writes if t == "helpdesk_set_status"]
    assert statuses == ["solved"]                       # TK-137: the ticket ends solved
    assert [a["amount"] for t, a in sw.writes if t == "payments_refund"] == [9200]


def test_an_error_answer_is_never_stored_as_done(tmp_path):
    class ErrorStatus(FakeWorld):
        left = 1

        def helpdesk_set_status(self, ticket_id, status, idempotency_key):
            if self.left:
                self.left -= 1
                return dict(UNAVAILABLE)     # an in-band 503 that bypassed unwrap
            return super().helpdesk_set_status(ticket_id, status, idempotency_key)
    w = ErrorStatus()
    state = State(str(tmp_path / "s.db"))
    d = Desk(w, state, V1, KeywordReader(), "1.0.0")
    w.add_order(order("HT-35", "s@x.com", [("Rain jacket", 18000, {})]))
    with pytest.raises(UnclearAnswer):
        ticket(d, w, "T-35", "s@x.com", "Rain jacket unused, tags on. Refund please.", "HT-35")
    out = ticket(d, w, "T-35", "s@x.com", "Rain jacket unused, tags on. Refund please.", "HT-35")
    assert out["status"] == "handled" and w.statuses["T-35"] == "solved"
    assert w.money() == [("refund", 17200)]             # the resume never paid twice


class AmbiguousRefunds(FakeWorld):
    """The first `n` refunds answer with no clear success (and do nothing)."""

    def __init__(self, n=1, answer=None):
        super().__init__()
        self.left, self.answer = n, answer if answer is not None else {}

    def payments_refund(self, order_id, line_id, amount_cents, idempotency_key, reason=""):
        if self.left:
            self.left -= 1
            self.calls.append("payments_refund")
            return dict(self.answer)
        return super().payments_refund(order_id, line_id, amount_cents, idempotency_key, reason)


@pytest.mark.parametrize("answer", [{}, {"status": "failed"}, {"error": "exceeds_remaining"},
                                    {"ok": False}])
def test_a_refund_without_a_clear_success_is_never_recorded_as_done(tmp_path, answer):
    w = AmbiguousRefunds(answer=answer)
    state = State(str(tmp_path / "s.db"))
    d = Desk(w, state, V1, KeywordReader(), "1.0.0")
    w.add_order(order("HT-30", "r@x.com", [("Rain jacket", 18000, {})]))
    with pytest.raises(UnclearAnswer):
        ticket(d, w, "T-30", "r@x.com", "Rain jacket unused, tags on. Refund please.", "HT-30")
    assert w.money() == [] and state.done_result("halden:T-30:HT-30-1:refund") is None
    # The retry sends the same call with the same key; the world pays exactly once.
    out = ticket(d, w, "T-30", "r@x.com", "Rain jacket unused, tags on. Refund please.", "HT-30")
    assert out["status"] == "handled" and w.money() == [("refund", 17200)]
    keys = [a["idempotency_key"] for a in w.of("payments_refund")]
    assert keys == ["halden:T-30:HT-30-1:refund"]


def test_retrying_world_repeats_with_the_same_arguments():
    seen = []

    class Flaky:
        def payments_refund(self, **kw):
            seen.append(kw)
            if len(seen) < 3:
                raise ServiceUnavailable("503")
            return {"ok": True}
    RetryingWorld(Flaky(), sleep=lambda s: None).payments_refund(idempotency_key="k", amount=1)
    assert len(seen) == 3 and all(s == seen[0] for s in seen)


# ---- fix 1: the keyword reader --------------------------------------------------------------
@pytest.mark.parametrize("text,condition", [
    ("My headlamp arrived today and the lens is cracked.", "damaged_on_arrival"),      # TK-104
    ("The sole of my approach shoes split along the side after normal hiking.",
     "defective"),                                                                     # TK-115
    ("These clearance wool socks got a hole on the first short walk.", "defective"),   # TK-130
    ("The seam on the pack tore after two trips.", "worn"),  # wear words alone stay worn
    ("Returning the hiking socks, unused, wrong size.", "unused"),                     # TK-131
    ("I got this jacket as a gift but it's the wrong size, tags still on.", "unused"),  # TK-126
    ("You sent me the wrong size, I ordered a medium but received a large.", "wrong_item"),
    ("This isn't what I ordered, you sent the wrong item.", "wrong_item"),
    ("Rain jacket too big, tags still on.", "unused"),
])
def test_keyword_conditions_from_run_2(text, condition):
    got = KeywordReader().read(Ticket("T", messages=[text])).condition
    if condition == "worn":
        assert got in ("worn", "unknown", "defective")   # not a claim we make either way
    else:
        assert got == condition, text


def test_kept_items_are_read_and_never_returned():
    f = KeywordReader().read(Ticket("T", messages=[
        "I'm sending back the pan from the cook kit, never used. Keeping the pot."]))
    assert f.kept_item_mentions == ["pot"] and "pan" in f.item_mentions


def test_tk109_kit_part_kept_is_excluded(tmp_path):
    w = FakeWorld()
    d = Desk(w, State(str(tmp_path / "s.db")), V1, KeywordReader(), "1.0.0")
    w.add_order(order("HT-31", "k@x.com", [("Cook kit", 12000, {"kit_parts": [
        {"name": "Pot", "list_price": 8000}, {"name": "Pan", "list_price": 6000}]})]))
    out = ticket(d, w, "T-31", "k@x.com", "Returning the pan from the cook kit, never used. "
                 "Keeping the pot. Refund please.", "HT-31")
    assert out["status"] == "handled"
    [(kind, amount)] = w.money()
    # R12: pan's share of $120 = 120 * 60/140 = $51.43, minus the $8 label (R5).
    assert kind == "refund" and amount == 4343


# ---- fix 1: the R3 guard --------------------------------------------------------------------
def test_tk104_damaged_on_arrival_is_replaced_never_refunded(tmp_path):
    w = FakeWorld()
    d = Desk(w, State(str(tmp_path / "s.db")), V1, KeywordReader(), "1.0.0")
    w.add_order(order("HT-32", "h@x.com", [("Headlamp", 4500, {})], delivered="2026-12-10",
                      shipping=695))
    out = ticket(d, w, "T-32", "h@x.com", "My headlamp arrived today and the lens is cracked.",
                 "HT-32", vnow="2026-12-11T09:00:00Z")
    assert w.money() == [] and len(w.of("payments_replacement")) == 1
    assert all(lb.get("free", True) for lb in w.of("payments_label"))
    assert out["status"] == "handled"


def test_guard_stops_a_halden_error_refund_before_replacement(monkeypatch):
    from apps.halden import policy as pol
    from apps.halden.models import Facts, Line, Order

    def refund_first(facts, order, chosen, day, vnow, policy):   # a planted bad branch
        a = pol.Action("refund", line_id="L1", rules=["R3"],
                       params={"amount_cents": 4500, "for_line": "L1"})
        return pol.Decision(actions=[a], rules=["R3"], status="solved",
                            policy_version=policy.version, summary="refund")
    monkeypatch.setattr(pol, "_halden_error", refund_first)
    o = Order(order_id="O1", customer_email="a@x.com", delivered_on=__import__(
        "datetime").date(2026, 12, 10), lines=[Line("L1", "Headlamp", 4500)], customer_id="c1")
    facts = Facts(intent="return", condition="damaged_on_arrival", item_mentions=["headlamp"])
    today = __import__("datetime").date(2026, 12, 11)
    dec = pol.decide(facts, o, pol.CustomerHistory(0), today, V1)
    assert dec.status == "with_person" and not [a for a in dec.actions
                                                if a.kind in ("refund", "credit")]
    # Declined or out of stock: money may move.
    for f in (Facts(intent="return", condition="damaged_on_arrival",
                    item_mentions=["headlamp"], declines_replacement=True),
              Facts(intent="return", condition="damaged_on_arrival",
                    item_mentions=["headlamp"], replacement_unavailable=["L1"])):
        assert pol.decide(f, o, pol.CustomerHistory(0), today, V1).status == "solved"


# ---- fix 4: gift credit to the recipient ----------------------------------------------------
def test_tk107_gift_credit_goes_to_the_recipient_who_wrote_in(tmp_path):
    w = FakeWorld()
    d = Desk(w, State(str(tmp_path / "s.db")), V1, KeywordReader(), "1.0.0")
    w.add_order(order("HT-33", "buyer@x.com", [("Trail shoes", 9000, {})], gift=True,
                      customer_id=customer_id_for("buyer@x.com")))
    out = ticket(d, w, "T-33", "friend@x.com", "These trail shoes were a gift, unused with "
                 "tags. Order HT-33.", "HT-33")
    [credit] = w.of("payments_credit")
    assert credit["customer"] == customer_id_for("friend@x.com")
    assert credit["customer"] != customer_id_for("buyer@x.com")
    assert credit["amount_cents"] == 8200 and out["status"] == "handled"     # E7: $90 - $8


def test_non_gift_credit_still_goes_to_the_orders_customer(tmp_path):
    w = FakeWorld()
    d = Desk(w, State(str(tmp_path / "s.db")), V1, KeywordReader(), "1.0.0")
    w.add_order(order("HT-34", "c@x.com", [("Rain jacket", 18000, {})],
                      customer_id=customer_id_for("c@x.com")))
    ticket(d, w, "T-34", "c@x.com", "Rain jacket unused, tags on. Store credit please.",
           "HT-34")
    [credit] = w.of("payments_credit")
    assert credit["customer"] == customer_id_for("c@x.com")


# ---- the reader reaches every app version ---------------------------------------------------
def test_deployer_passes_reader_and_model_keys_but_not_front_door_secrets(tmp_path,
                                                                           monkeypatch):
    from factory.deployer import Deployer
    for k, v in {"READER": "llm", "READER_API_KEY": "k1", "READER_FALLBACK_API_KEY": "k2",
                 "READER_BASE_URL": "https://m.example/v1", "SIMHOURS_MODEL_API_KEY": "k3",
                 "SIMHOURS_MODEL_OPENAI_BASE_URL": "https://s.example/v1",
                 "SIMHOURS_SIGNING_SECRET": "whsec_x", "SIMHOURS_RELAY_KEY": "r"}.items():
        monkeypatch.setenv(k, v)
    dep = Deployer(str(tmp_path), router=None)
    for version, policy in (("1.0.0", "v1"), ("1.1.0", "v2")):
        env = dep.child_env("p-1", version, policy, "https://w/mcp", "tok", 9999)
        for k in ("READER", "READER_API_KEY", "READER_FALLBACK_API_KEY", "READER_BASE_URL",
                  "SIMHOURS_MODEL_API_KEY", "SIMHOURS_MODEL_OPENAI_BASE_URL"):
            assert k in env, (version, k)
        assert "SIMHOURS_SIGNING_SECRET" not in env and "SIMHOURS_RELAY_KEY" not in env
        assert env["APP_VERSION"] == version


def test_app_start_logs_the_active_reader_without_keys(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("READER", "llm")
    monkeypatch.setenv("READER_API_KEY", "sk-secret-123")
    monkeypatch.setenv("HALDEN_STATE_DB", str(tmp_path / "s.db"))
    monkeypatch.setenv("HALDEN_NO_DOTENV", "1")
    from apps.halden.service import create_app
    with caplog.at_level(logging.INFO, logger="halden"):
        create_app(world=FakeWorld())
    line = next(r.getMessage() for r in caplog.records if "reader:" in r.getMessage())
    assert "reader: llm (" in line and "sk-secret" not in caplog.text
    assert describe_reader(get_reader()).startswith("llm")
    monkeypatch.setenv("READER", "keyword")
    assert describe_reader(get_reader()) == "keyword (READER=keyword)"
