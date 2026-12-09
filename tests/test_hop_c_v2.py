"""Tests for hop C rules v2 (the strong rule baseline)."""

from datetime import datetime, timezone

import pytest

from src.ingest.razorpay_style_generator import generate_payments
from src.ingest.settlement_chain import build_settlement_chain
from src.matching.evaluate import evaluate_hop_c
from src.matching.hop_c_v2 import reconcile_hop_c_v2

GW = "NEFT CR-RAZORPAY SOFTWARE PVT LTD"


def _setl(sid, day, amount_paise, utr):
    return {"id": sid, "amount": amount_paise, "utr": utr,
            "created_at": int(datetime(2026, 9, day, tzinfo=timezone.utc).timestamp())}


def _row(txn_id, day, narration, credit=0.0, debit=0.0):
    d = f"2026-09-{day:02d}"
    return {"txn_id": txn_id, "txn_date": d, "value_date": d, "narration": narration,
            "credit": credit, "debit": debit, "balance": 0.0}


def _pairs(out):
    return {m["txn_id"]: m["settlement_ids"] for m in out["matches"]}


@pytest.mark.parametrize("seed", range(15))
def test_v2_is_perfect_on_the_dev_format(seed):
    chain = build_settlement_chain(generate_payments(n=80, seed=seed), seed=seed)
    scored = evaluate_hop_c(reconcile_hop_c_v2(chain["settlements"], chain["bank_statement"]), chain["ground_truth"])
    assert scored["mistakes"] == []


def test_returned_credit_is_skipped_and_the_late_recredit_matched():
    out = reconcile_hop_c_v2(
        [_setl("s1", 3, 1_000_000, "111122223333")],
        [_row("b1", 3, f"{GW}-111122223333", credit=10_000.00),
         _row("b2", 4, "NEFT RETURN-111122223333-ACCT VALIDATION FAILED", debit=10_000.00),
         _row("b3", 10, GW, credit=10_000.00)])  # 7 days later: outside v1's window
    assert _pairs(out) == {"b3": ["s1"]}
    assert out["returned_credit_ids"] == ["b1"]


def test_credit_short_by_a_charge_matches_only_when_unique():
    one = reconcile_hop_c_v2([_setl("s1", 3, 1_000_000, "1" * 12)], [_row("b1", 3, GW, credit=9_988.20)])
    assert _pairs(one) == {"b1": ["s1"]} and one["matches"][0]["stage"] == "net_of_charge"

    two = reconcile_hop_c_v2([_setl("s1", 3, 1_000_000, "1" * 12), _setl("s2", 3, 1_000_500, "2" * 12)],
                             [_row("b1", 3, GW, credit=9_988.20)])
    assert two["matches"] == [], "two payouts within a charge of the credit: never guess"


def test_bulk_credit_short_by_a_charge_matches_the_unique_combination():
    out = reconcile_hop_c_v2([_setl("s1", 1, 1_000_000, "1" * 12), _setl("s2", 2, 2_500_000, "2" * 12)],
                             [_row("b1", 2, f"{GW}-BULK STLMT", credit=34_976.40)])
    assert _pairs(out) == {"b1": ["s1", "s2"]}


def test_gap_bigger_than_a_charge_and_non_gateway_credits_never_match():
    out = reconcile_hop_c_v2([_setl("s1", 3, 1_000_000, "1" * 12)],
                             [_row("b1", 3, GW, credit=9_900.00),
                              _row("b2", 3, "NEFT CR-ACME TRADERS-INV1234", credit=10_000.00)])
    assert out["matches"] == []


def test_two_credits_competing_for_one_payout_match_neither():
    out = reconcile_hop_c_v2([_setl("s1", 3, 1_000_000, "1" * 12)],
                             [_row("b1", 9, GW, credit=10_000.00), _row("b2", 10, GW, credit=10_000.00)])
    assert out["matches"] == []
