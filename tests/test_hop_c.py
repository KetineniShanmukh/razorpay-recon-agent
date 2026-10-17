"""Tests for hop C (settlements <-> bank statement) rules and scoring.

Hand-built cases cover each stage, and especially the cases where a stage
must refuse to match: a wrong match hides a real problem behind a false
"all good", so refusing is the safe failure."""

from datetime import datetime, timezone

import pytest

from src.ingest.razorpay_style_generator import generate_payments
from src.ingest.settlement_chain import CLUB_MAX_GAP_DAYS, build_settlement_chain
from src.matching.evaluate import evaluate_hop_c
from src.matching.hop_c import reconcile_hop_c

GW = "NEFT CR-RAZORPAY SOFTWARE PVT LTD"


def _setl(sid: str, day: int, amount_paise: int, utr: str) -> dict:
    ts = int(datetime(2026, 9, day, tzinfo=timezone.utc).timestamp())
    return {"id": sid, "amount": amount_paise, "utr": utr, "created_at": ts}


def _credit(txn_id: str, day: int, rupees: float, narration: str) -> dict:
    d = f"2026-09-{day:02d}"
    return {"txn_id": txn_id, "txn_date": d, "value_date": d, "narration": narration,
            "credit": rupees, "debit": 0.0, "balance": 0.0}


def _matched(out: dict) -> dict:
    return {m["txn_id"]: (m["stage"], m["settlement_ids"]) for m in out["matches"]}


@pytest.mark.parametrize("seed", range(15))
def test_rules_make_no_wrong_matches_on_generated_data(seed):
    chain = build_settlement_chain(generate_payments(n=80, seed=seed), seed=seed)
    scored = evaluate_hop_c(reconcile_hop_c(chain["settlements"], chain["bank_statement"]), chain["ground_truth"])
    assert scored["wrong_match"] == 0 and scored["false_positives"] == 0
    assert scored["mistakes"] == []


def test_full_utr_matches_even_when_the_credit_is_late():
    out = reconcile_hop_c([_setl("s1", 3, 1_000_000, "111122223333")],
                          [_credit("b1", 10, 10_000.00, f"{GW}-111122223333")])
    assert _matched(out) == {"b1": ("utr_exact", ["s1"])}
    assert out["matches"][0]["days_late"] == 7


def test_full_utr_with_wrong_amount_is_not_matched_on_utr_alone():
    out = reconcile_hop_c([_setl("s1", 3, 1_000_000, "111122223333")],
                          [_credit("b1", 3, 9_990.00, f"{GW}-111122223333")])
    assert out["matches"] == []
    assert out["unmatched_settlement_ids"] == ["s1"]


def test_truncated_utr_matches_only_if_it_identifies_exactly_one_payout():
    unique = reconcile_hop_c([_setl("s1", 3, 500_000, "987650000001"), _setl("s2", 3, 700_000, "123450000002")],
                             [_credit("b1", 3, 5_000.00, f"{GW}-98765")])
    assert _matched(unique)["b1"] == ("utr_partial", ["s1"])

    # Same amount AND same UTR prefix: the partial UTR can't tell them apart,
    # and neither can amount + date, so nothing may be matched.
    shared = reconcile_hop_c([_setl("s1", 3, 500_000, "987650000001"), _setl("s2", 3, 500_000, "987650000002")],
                             [_credit("b1", 3, 5_000.00, f"{GW}-98765")])
    assert shared["matches"] == []
    assert shared["ambiguous"] and shared["ambiguous"][0]["txn_id"] == "b1"


def test_amount_and_date_match_needs_the_gateway_in_the_narration():
    out = reconcile_hop_c([_setl("s1", 3, 4_200_000, "111122223333")],
                          [_credit("b1", 3, 42_000.00, "NEFT CR-ACME TRADERS-INV1234")])
    assert out["matches"] == [], "a customer's direct transfer must never be taken for a payout"

    out = reconcile_hop_c([_setl("s1", 3, 4_200_000, "111122223333")],
                          [_credit("b1", 4, 42_000.00, GW)])
    assert _matched(out) == {"b1": ("amount_date", ["s1"])}


def test_two_payouts_with_the_same_amount_are_left_ambiguous():
    out = reconcile_hop_c([_setl("s1", 3, 4_200_000, "111122223333"), _setl("s2", 4, 4_200_000, "444455556666")],
                          [_credit("b1", 4, 42_000.00, GW)])
    assert out["matches"] == []
    [amb] = out["ambiguous"]
    assert sorted(c[0] for c in amb["candidates"]) == ["s1", "s2"]


def test_credit_outside_the_date_window_is_not_matched_by_amount():
    out = reconcile_hop_c([_setl("s1", 3, 4_200_000, "111122223333")],
                          [_credit("b1", 3 + 4, 42_000.00, GW)])
    assert out["matches"] == []


def test_bulk_credit_is_split_back_into_its_payouts_by_exact_sum():
    settlements = [_setl("s1", 1, 1_000_000, "1" * 12), _setl("s2", 2, 2_500_000, "2" * 12),
                   _setl("s3", 2, 777_700, "3" * 12)]
    out = reconcile_hop_c(settlements, [_credit("b1", 2, 35_000.00, f"{GW}-BULK STLMT")])
    assert _matched(out) == {"b1": ("subset_sum", ["s1", "s2"])}
    assert out["unmatched_settlement_ids"] == ["s3"]


def test_bulk_credit_with_two_fitting_combinations_is_left_ambiguous():
    settlements = [_setl("s1", 1, 1_000_000, "1" * 12), _setl("s2", 2, 2_000_000, "2" * 12),
                   _setl("s3", 1, 1_500_000, "3" * 12), _setl("s4", 2, 1_500_000, "4" * 12)]
    out = reconcile_hop_c(settlements, [_credit("b1", 2, 30_000.00, f"{GW}-BULK STLMT")])
    assert out["matches"] == []
    [amb] = out["ambiguous"]
    assert sorted(map(sorted, amb["candidates"])) == [["s1", "s2"], ["s3", "s4"]]


def test_payout_that_never_arrived_stays_unmatched():
    out = reconcile_hop_c([_setl("s1", 3, 1_000_000, "111122223333")], [])
    assert out["unmatched_settlement_ids"] == ["s1"]


def test_scorer_separates_wrong_matches_from_misses():
    chain = build_settlement_chain(generate_payments(n=80, seed=3), seed=3)
    out = reconcile_hop_c(chain["settlements"], chain["bank_statement"])
    first, second = out["matches"][0], out["matches"][1]
    out["matches"] = [{**first, "txn_id": second["txn_id"]}] + out["matches"][2:]
    scored = evaluate_hop_c(out, chain["ground_truth"])
    assert scored["wrong_match"] == len(first["settlement_ids"])
    assert scored["missed"] == len(second["settlement_ids"])


@pytest.mark.parametrize("seed", range(30))
def test_generator_only_clubs_payouts_close_together(seed):
    # Regression: the generator once clubbed list-neighbours 6 days apart, which
    # no bank would batch together (seed 5).
    chain = build_settlement_chain(generate_payments(n=80, seed=seed), seed=seed)
    settled_on = {s["id"]: s["created_at"] for s in chain["settlements"]}
    for row in chain["ground_truth"]["hop_c"]["bank_rows"]:
        if len(row["settlement_ids"]) > 1:
            days = [settled_on[sid] for sid in row["settlement_ids"]]
            assert (max(days) - min(days)) / 86400 <= CLUB_MAX_GAP_DAYS
