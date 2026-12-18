"""A change order's diff catches method, channel and cutoff changes, not only numbers
(Larkspur run 1 caught only the approval limit)."""
from factory.change import code_changes, derive

MOLD = {"product": "p", "client": "c", "rules": [], "facts": {},
        "constants": {"refund_method_spoiled": {"value": "store_credit", "unit": "text"},
                      "refund_method_missing": {"value": "card", "unit": "text"},
                      "refund_window_days": {"value": 7, "unit": "days"}},
        "approval": {"limit_cents": None, "channel": "approvals"}}
TEXT = ("Two changes from now: refunds for missing items over €20 need approval in #finance-ops, "
        "and spoiled items with a photo are refunded to the card instead of credited. "
        "Thursday's packing cutoff moves to Tuesday 12:00.")


def test_code_reads_channel_method_and_cutoff():
    got = code_changes(MOLD, TEXT)
    assert got["approval_channel"] == "finance-ops"
    assert got["constants"] == {"refund_method_spoiled": "card"}
    assert got["cutoffs"] == {"thu": "tue 12:00"}


def test_derive_records_them_in_the_diff_and_the_mold():
    new, diff = derive(MOLD, TEXT, "chg-1")
    assert diff["constants"]["refund_method_spoiled"] == ["store_credit", "card"]
    assert diff["approval_channel"] == ["approvals", "finance-ops"]
    assert diff["cutoffs"] == {"thu": [None, "tue 12:00"]}
    assert new["constants"]["refund_method_spoiled"]["value"] == "card"
    assert new["approval"]["channel"] == "finance-ops"
    assert new["constants"]["packing_cutoff_thu"]["value"] == "tue 12:00"
    assert "refund_method_missing" not in diff["constants"]


def test_no_change_no_diff():
    assert code_changes(MOLD, "Please keep replies short.") == {"constants": {}, "cutoffs": {}}


def test_limit_in_euros_and_not_the_old_one():
    from factory.change import regex_limit
    t = ("Refunds for missing items over €20 need approval in #accounts (no approval was "
         "needed below €300 before).")
    assert regex_limit(t) == 2000
    assert regex_limit("Any refund above $150 needs approval.") == 15000
