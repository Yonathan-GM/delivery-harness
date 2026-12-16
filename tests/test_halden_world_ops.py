"""The desk on halden-trail 2.0.0's real operations (World Viewer): shipping line,
credit_line's customer, a label per line, exchange skus, R11 by customer id, R6 credited,
approval subject and reason."""
import json

import pytest

from apps.halden.policy import V1
from apps.halden.reader import KeywordReader
from apps.halden.service import Desk
from apps.halden.state import State
from apps.halden.world import FakeWorld, customer_id_for

VNOW = "2026-12-14T09:00:00Z"


@pytest.fixture
def desk(tmp_path):
    w = FakeWorld()
    return Desk(w, State(str(tmp_path / "s.db")), V1, KeywordReader(), "1.0.0"), w


def order(order_id, email, lines, delivered="2026-12-01", gift=False, shipping=0, **extra):
    return {"order_id": order_id, "customer_email": email, "delivered_on": delivered,
            "gift": gift, "dispute_open": False, "shipping_fee": shipping,
            "lines": [{"line_id": f"{order_id}-{i + 1}", "name": name, "paid": paid,
                       "final_sale": False, **ln_extra}
                      for i, (name, paid, ln_extra) in enumerate(lines)], **extra}


def ticket(d, w, tid, email, text, order_id, vnow=VNOW):
    w.add_ticket(tid, email, text)
    return d.handle({"kind": "ticket.created", "virtual_now": vnow,
                     "payload": {"ticket_id": tid, "order_id": order_id}})


# ---- R5 shipping line, R6 item lines only, R10 per item -------------------------------------
def test_shipping_refund_is_its_own_refund_line_and_r6_caps_items_only(desk):
    d, w = desk
    w.add_order(order("HT-10", "a@x.com", [("Headlamp", 4500, {"refunded": 4000})],
                      delivered="2026-12-10", shipping=695))
    ticket(d, w, "T-10", "a@x.com", "Headlamp arrived cracked, no replacement please.",
           "HT-10", vnow="2026-12-11T09:00:00Z")
    item, ship = w.of("payments_refund")
    assert (item["line_id"], item["amount_cents"]) == ("HT-10-1", 500)      # R6: 4500 - 4000
    assert (ship["line_id"], ship["amount_cents"]) == ("HT-10-ship", 695)   # shipping in full
    assert item["idempotency_key"] != ship["idempotency_key"]


def test_r10_counts_an_items_shipping_with_it(desk):
    d, w = desk
    w.add_order(order("HT-11", "b@x.com", [("Camp chair", 24500, {})], delivered="2026-12-10",
                      shipping=695))
    out = ticket(d, w, "T-11", "b@x.com", "The camp chair arrived broken. Refund please, "
                 "no replacement.", "HT-11", vnow="2026-12-11T09:00:00Z")
    assert out["status"] == "deferred" and w.money() == []        # $245 + $6.95 > $250
    [ap] = w.of("teamchat_request_approval")
    assert ap["amount_cents"] == 25195


# ---- credit_line takes the customer id ---------------------------------------------------
def test_gift_credit_lines_carry_the_customer_id(desk):
    d, w = desk
    w.add_order(order("HT-12", "giver@x.com", [("Fleece", 9000, {})], delivered="2026-12-10",
                      gift=True, shipping=500))
    ticket(d, w, "T-12", "giver@x.com", "The fleece arrived torn. Store credit please, no "
           "replacement.", "HT-12", vnow="2026-12-11T09:00:00Z")
    credits = w.of("payments_credit")
    assert [(c["line_id"], c["amount_cents"]) for c in credits] == [("HT-12-1", 9000),
                                                                     ("HT-12-ship", 500)]
    assert {c["customer"] for c in credits} == {customer_id_for("giver@x.com")}


def test_customer_id_comes_from_the_ticket_when_the_order_has_none(desk):
    d, w = desk
    w.add_order(order("HT-13", "c@x.com", [("Rain jacket", 18000, {})], customer_id=""))
    ticket(d, w, "T-13", "c@x.com", "Rain jacket unused, tags on. Store credit please.", "HT-13")
    [credit] = w.of("payments_credit")
    assert credit["customer"] == customer_id_for("c@x.com") and credit["amount_cents"] == 17200


# ---- one label per returned line; the fee once ----------------------------------------------
def test_a_label_per_returned_line_and_the_fee_once(desk):
    d, w = desk
    w.add_order(order("HT-14", "d@x.com", [("Rain jacket", 18000, {}), ("Wool gloves", 3000, {})]))
    ticket(d, w, "T-14", "d@x.com", "Returning the rain jacket and the wool gloves, both "
           "unused. Refund please.", "HT-14")
    assert sorted(lb["line_id"] for lb in w.of("payments_label")) == ["HT-14-1", "HT-14-2"]
    assert all(lb["free"] is False for lb in w.of("payments_label"))
    assert w.money() == [("refund", 17200), ("refund", 3000)]   # $8 taken once


# ---- exchanges need a sku ------------------------------------------------------------------
def test_exchange_with_a_named_sku(desk):
    d, w = desk
    w.add_order(order("HT-15", "e@x.com", [("Rain jacket", 18000, {"sku": "HT-JKT-M"})]))
    ticket(d, w, "T-15", "e@x.com", "Rain jacket unused, too small. Exchange it for SKU "
           "HT-JKT-L please.", "HT-15")
    [ex] = w.of("payments_exchange")
    assert ex["sku"] == "HT-JKT-L" and w.statuses["T-15"] == "solved"


def test_exchange_for_the_same_item_uses_the_lines_sku(desk):
    d, w = desk
    w.add_order(order("HT-16", "f@x.com", [("Rain jacket", 18000, {"sku": "HT-JKT-M"})]))
    ticket(d, w, "T-16", "f@x.com", "The rain jacket is unused, I'd like an exchange for "
           "exactly the same one.", "HT-16")
    assert w.of("payments_exchange")[0]["sku"] == "HT-JKT-M"


def test_exchange_without_a_sku_is_offered_and_waits(desk):
    d, w = desk
    w.add_order(order("HT-17", "g@x.com", [("Rain jacket", 18000, {"sku": "HT-JKT-M"})]))
    out = ticket(d, w, "T-17", "g@x.com", "Rain jacket unused, can I exchange it?", "HT-17")
    assert w.of("payments_exchange") == [] and w.money() == [] and w.of("payments_label") == []
    assert w.statuses["T-17"] == "waiting_on_customer"
    assert "offered an exchange" in out["summary"]
    [reply] = w.replies("T-17")
    assert "SKU" in reply and "exchange" in reply


# ---- R11 by customer id over 90 days; R6 with credited ---------------------------------------
def test_r11_counts_returns_by_customer_id_over_90_days(desk):
    d, w = desk
    w.add_order(order("HT-18", "h@x.com", [("Rain jacket", 18000, {})]))
    asked = []
    real = w.helpdesk_customer_returns
    w.helpdesk_customer_returns = lambda customer, days: asked.append((customer, days)) or real(
        customer, days)
    w.returns[customer_id_for("h@x.com")] = 4
    ticket(d, w, "T-18", "h@x.com", "Rain jacket unused, refund please.", "HT-18")
    assert asked == [(customer_id_for("h@x.com"), 90)]
    assert w.statuses["T-18"] == "with_person" and w.money() == []


def test_r6_subtracts_what_was_already_credited(desk):
    d, w = desk
    w.add_order(order("HT-19", "i@x.com", [("Rain jacket", 18000, {"credited": 10000})]))
    out = ticket(d, w, "T-19", "i@x.com", "Rain jacket unused, tags on, refund please.", "HT-19")
    assert w.money() == [("refund", 7200)]           # min(18000, 18000-10000) - $8 label
    assert "R6" in out["summary"]


# ---- approvals: subject = ticket id, reason names the rules ----------------------------------
def test_approval_subject_is_the_ticket_and_reason_names_the_rules(desk):
    d, w = desk
    w.add_order(order("HT-20", "j@x.com", [("Two-person tent", 42000, {})], delivered="2026-11-28"))
    ticket(d, w, "T-20", "j@x.com", "Returning the two-person tent, unused. Refund please.",
           "HT-20")
    [ap] = w.of("teamchat_request_approval")
    assert ap["subject"] == "T-20" and ap["channel"] == "refund-approvals"
    assert "R10" in ap["reason"] and "R1" in ap["reason"] and ap["amount_cents"] == 41200


# ---- shapes we cannot read: log WORLD SHAPE MISMATCH (names, no values) + internal note ----
def test_shipping_fee_without_a_shipping_line_is_logged_and_noted(desk, caplog):
    d, w = desk
    w.add_order(order("HT-21", "k@x.com", [("Headlamp", 4500, {})], delivered="2026-12-10"))
    w.orders["HT-21"]["shipping_charge"] = 695     # a fee, but no line we recognise
    w.orders["HT-21"]["shipping_fee"] = 695
    with caplog.at_level("WARNING", logger="halden"):
        ticket(d, w, "T-21", "k@x.com", "Headlamp arrived cracked, no replacement please.",
               "HT-21", vnow="2026-12-11T09:00:00Z")
    assert w.money() == [("refund", 4500)]                       # item only, as before
    [line] = [r.getMessage() for r in caplog.records if "WORLD SHAPE MISMATCH" in r.getMessage()]
    assert "order HT-21" in line and "no shipping line" in line
    assert "shipping_charge" in line and "lines[].paid" in line   # field names...
    assert "695" not in line and "k@x.com" not in line            # ...never values
    [note] = [a["text"] for a in w.of("helpdesk_note") if a["ticket_id"] == "T-21"]
    assert "shipping line" in note and "HT-21" in note and "695" not in note


def test_no_customer_id_is_logged_and_noted(desk, caplog):
    d, w = desk
    w.add_order(order("HT-22", "l@x.com", [("Rain jacket", 18000, {})], customer_id=""))
    w.add_ticket("T-22", "l@x.com", "Rain jacket unused, refund please.")
    w.tickets["T-22"]["ticket"]["customer"] = ""                  # no id on the ticket either
    with caplog.at_level("WARNING", logger="halden"):
        d.handle({"kind": "ticket.created", "virtual_now": VNOW,
                  "payload": {"ticket_id": "T-22", "order_id": "HT-22"}})
        d.handle({"kind": "ticket.created", "virtual_now": VNOW,   # repeat: no second note
                  "payload": {"ticket_id": "T-22", "order_id": "HT-22"}})
    msgs = [r.getMessage() for r in caplog.records if "WORLD SHAPE MISMATCH" in r.getMessage()]
    assert len(msgs) == 1 and "no customer id" in msgs[0] and "customer_email" in msgs[0]
    assert "l@x.com" not in msgs[0]
    [note] = w.of("helpdesk_note")
    assert "no customer id" in note["text"] and note["ticket_id"] == "T-22"
    assert w.money() == [("refund", 17200)]                      # the refund itself goes ahead


def test_a_readable_order_gets_no_shape_note(desk, caplog):
    d, w = desk
    w.add_order(order("HT-23", "m@x.com", [("Headlamp", 4500, {})], delivered="2026-12-10",
                      shipping=695))
    with caplog.at_level("WARNING", logger="halden"):
        ticket(d, w, "T-23", "m@x.com", "Headlamp arrived cracked, no replacement please.",
               "HT-23", vnow="2026-12-11T09:00:00Z")
    assert "WORLD SHAPE MISMATCH" not in caplog.text and w.of("helpdesk_note") == []


# ---- no customer id: never attempt credit_line; note + with_person ---------------------------
def no_customer(w, tid, email, text, order_id):
    w.orders[order_id]["customer_id"] = ""
    w.add_ticket(tid, email, text)
    w.tickets[tid]["ticket"]["customer"] = ""


def test_credit_without_a_customer_id_goes_to_a_person(desk):
    d, w = desk
    w.add_order(order("HT-24", "n@x.com", [("Rain jacket", 18000, {})]))
    no_customer(w, "T-24", "n@x.com", "Rain jacket unused, tags on. Store credit please.", "HT-24")
    out = d.handle({"kind": "ticket.created", "virtual_now": VNOW,
                    "payload": {"ticket_id": "T-24", "order_id": "HT-24"}})
    assert "payments_credit" not in w.calls and w.money() == []     # never attempted
    assert w.of("payments_label") == [] and w.statuses["T-24"] == "with_person"
    assert out["status"] == "handled" and "no customer id" in out["summary"]
    notes = [a["text"] for a in w.of("helpdesk_note")]
    assert any("$172.00" in n and "credit_line was not attempted" in n for n in notes)
    [reply] = w.replies("T-24")
    assert "member of our team" in reply


def test_gift_credit_above_the_limit_without_customer_id_asks_no_approval(desk):
    d, w = desk
    w.add_order(order("HT-25", "o@x.com", [("Two-person tent", 42000, {})],
                      delivered="2026-12-10", gift=True))
    no_customer(w, "T-25", "o@x.com", "The tent arrived torn. No replacement please.", "HT-25")
    d.handle({"kind": "ticket.created", "virtual_now": "2026-12-11T09:00:00Z",
              "payload": {"ticket_id": "T-25", "order_id": "HT-25"}})
    assert "payments_credit" not in w.calls and w.of("teamchat_request_approval") == []
    assert w.statuses["T-25"] == "with_person"


def test_refund_without_a_customer_id_still_goes_ahead(desk):
    d, w = desk
    w.add_order(order("HT-26", "p@x.com", [("Rain jacket", 18000, {})]))
    no_customer(w, "T-26", "p@x.com", "Rain jacket unused, refund please.", "HT-26")
    d.handle({"kind": "ticket.created", "virtual_now": VNOW,
              "payload": {"ticket_id": "T-26", "order_id": "HT-26"}})
    assert w.money() == [("refund", 17200)] and w.statuses["T-26"] == "solved"


# ---- R11 count: readable shapes only; anything else -> a person ---------------------------
from datetime import date  # noqa: E402

from apps.halden.world import count_returns  # noqa: E402


@pytest.mark.parametrize("raw,expected", [
    (4, 4),
    ({"count": 2}, 2),
    ([{"id": "r1"}, {"id": "r2"}], 2),
    ({"returns": [{"arrived_at": "2026-12-01"}, {"arrived_at": "2026-08-01"},
                  {"arrived_on": "2026-09-20T10:00:00Z"}, {"id": "undated"}]}, 3),
    ({"returns": []}, 0),
    (True, None), ({"count": "3"}, None), ({"total_returns": 3}, None), ("three", None),
    (None, None), ({"count": -1}, None),
])
def test_count_returns_shapes(raw, expected):
    assert count_returns(raw, date(2026, 12, 14), 90) == expected


def test_unreadable_returns_answer_goes_to_a_person_and_is_saved(tmp_path):
    w = FakeWorld()
    samples = tmp_path / "samples"
    d = Desk(w, State(str(tmp_path / "s.db")), V1, KeywordReader(), "1.0.0", samples_dir=samples)
    w.add_order(order("HT-30", "q@x.com", [("Rain jacket", 18000, {})]))
    odd = {"customer": "cus_x", "summary": {"recent": "a few"}}
    w.helpdesk_customer_returns = lambda customer, days: odd
    out = ticket(d, w, "T-30", "q@x.com", "Rain jacket unused, refund please.", "HT-30")
    assert out["status"] == "handled" and "could not be checked" in out["summary"]
    assert w.money() == [] and w.statuses["T-30"] == "with_person"     # never read as 0
    [note] = [a["text"] for a in w.of("helpdesk_note")]
    assert "R11" in note and "could not be checked" in note
    assert json.loads((samples / "customer_returns.json").read_text()) == odd


def test_dated_returns_outside_90_days_do_not_count(tmp_path):
    w = FakeWorld()
    d = Desk(w, State(str(tmp_path / "s.db")), V1, KeywordReader(), "1.0.0",
             samples_dir=tmp_path / "samples")
    w.add_order(order("HT-31", "r@x.com", [("Rain jacket", 18000, {})]))
    old = [{"arrived_at": "2026-06-01"}] * 5 + [{"arrived_at": "2026-12-01"}]
    w.helpdesk_customer_returns = lambda customer, days: {"returns": old}
    ticket(d, w, "T-31", "r@x.com", "Rain jacket unused, refund please.", "HT-31")
    assert w.money() == [("refund", 17200)]               # 1 recent return: R11 not hit
