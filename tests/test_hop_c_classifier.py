"""Tests for the hop C exception classifier."""

import copy
from datetime import datetime, timezone

import pytest

from src.exceptions.hop_c_classifier import classify_hop_c
from src.ingest.razorpay_style_generator import generate_payments
from src.ingest.settlement_chain import build_settlement_chain
from src.matching.evaluate import evaluate_hop_c_exceptions
from src.matching.hop_c import reconcile_hop_c

GW = "NEFT CR-RAZORPAY SOFTWARE PVT LTD"


def _setl(sid: str, day: int, amount_paise: int, utr: str) -> dict:
    return {"id": sid, "amount": amount_paise, "utr": utr,
            "created_at": int(datetime(2026, 9, day, tzinfo=timezone.utc).timestamp())}


def _row(txn_id: str, day: int, narration: str, credit: float = 0.0, debit: float = 0.0) -> dict:
    d = f"2026-09-{day:02d}"
    return {"txn_id": txn_id, "txn_date": d, "value_date": d, "narration": narration,
            "credit": credit, "debit": debit, "balance": 0.0}


def _classify(settlements, bank):
    out = reconcile_hop_c(settlements, bank)
    return out, {(e["subject"], e["id"]): e for e in classify_hop_c(settlements, bank, out)}


@pytest.mark.parametrize("seed", range(15))
def test_every_leftover_is_labelled_correctly_with_hints_containing_the_truth(seed):
    chain = build_settlement_chain(generate_payments(n=80, seed=seed), seed=seed)
    out = reconcile_hop_c(chain["settlements"], chain["bank_statement"])
    scored = evaluate_hop_c_exceptions(
        classify_hop_c(chain["settlements"], chain["bank_statement"], out), out, chain["ground_truth"])
    assert scored["mistakes"] == []


def test_classifier_labels_but_never_changes_the_rules_matches():
    chain = build_settlement_chain(generate_payments(n=80, seed=3), seed=3)
    out = reconcile_hop_c(chain["settlements"], chain["bank_statement"])
    before = copy.deepcopy(out)
    classify_hop_c(chain["settlements"], chain["bank_statement"], out)
    assert out == before


def test_clean_matches_produce_no_exceptions():
    _, exc = _classify([_setl("s1", 3, 1_000_000, "111122223333")],
                       [_row("b1", 3, f"{GW}-111122223333", credit=10_000.00)])
    assert exc == {}


def test_returned_credit_flags_the_rules_match_and_points_to_the_recredit():
    settlements = [_setl("s1", 3, 1_000_000, "111122223333")]
    bank = [_row("b1", 3, f"{GW}-111122223333", credit=10_000.00),
            _row("b2", 4, "NEFT RETURN-111122223333-ACCT VALIDATION FAILED", debit=10_000.00),
            _row("b3", 7, GW, credit=10_000.00)]
    out, exc = _classify(settlements, bank)
    assert out["matches"][0]["txn_id"] == "b1", "the frozen rules still fall for the trap"
    assert exc[("settlement", "s1")]["type"] == "reversed_credit"
    assert exc[("settlement", "s1")]["related_txn_ids"] == ["b1", "b3"]
    assert exc[("bank_row", "b2")]["type"] == "reversal_debit"
    assert exc[("bank_row", "b3")]["candidates"] == [["s1"]]


def test_credit_a_few_rupees_short_is_offered_as_a_candidate_not_matched():
    _, exc = _classify([_setl("s1", 3, 1_000_000, "111122223333")],
                       [_row("b1", 3, GW, credit=9_988.20)])
    e = exc[("settlement", "s1")]
    assert e["type"] == "short_credit_candidate" and e["related_txn_ids"] == ["b1"]
    assert "Rs.11.80" in e["explanation"]


def test_gap_bigger_than_a_bank_charge_is_not_offered():
    _, exc = _classify([_setl("s1", 3, 1_000_000, "111122223333")],
                       [_row("b1", 3, GW, credit=9_900.00)])  # Rs.100 short: not a bank charge
    assert exc[("settlement", "s1")]["type"] == "credit_not_found"
    assert exc[("bank_row", "b1")]["candidates"] == []


def test_bulk_credit_short_by_a_charge_suggests_the_combination():
    settlements = [_setl("s1", 1, 1_000_000, "1" * 12), _setl("s2", 2, 2_500_000, "2" * 12)]
    _, exc = _classify(settlements, [_row("b1", 2, f"{GW}-BULK STLMT", credit=34_976.40)])
    for sid in ("s1", "s2"):
        assert exc[("settlement", sid)]["type"] == "short_bulk_credit_candidate"
        assert exc[("settlement", sid)]["candidates"] == [["s1", "s2"]]


def test_non_gateway_credits_are_never_offered_payout_candidates():
    _, exc = _classify([_setl("s1", 3, 1_000_000, "111122223333")],
                       [_row("b1", 3, "NEFT CR-ACME TRADERS-INV1234", credit=9_988.20),
                        _row("b2", 3, "INT.PD 03-09-2026", credit=120.00)])
    assert exc[("bank_row", "b1")]["type"] == "non_gateway_credit"
    assert exc[("bank_row", "b2")]["type"] == "interest_credit"
    assert exc[("settlement", "s1")]["type"] == "credit_not_found"


def test_bank_charge_is_linked_only_when_one_credit_that_day():
    one = [_setl("s1", 3, 1_000_000, "111122223333")]
    _, exc = _classify(one, [_row("b1", 3, f"{GW}-111122223333", credit=10_000.00),
                             _row("b2", 3, "NEFT INWARD CHGS INCL GST", debit=11.80)])
    assert exc[("bank_row", "b2")]["related_txn_ids"] == ["b1"]

    two = one + [_setl("s2", 3, 2_000_000, "444455556666")]
    _, exc = _classify(two, [_row("b1", 3, f"{GW}-111122223333", credit=10_000.00),
                             _row("b3", 3, f"{GW}-444455556666", credit=20_000.00),
                             _row("b2", 3, "NEFT INWARD CHGS INCL GST", debit=11.80)])
    assert exc[("bank_row", "b2")]["type"] == "bank_charge_debit"
    assert exc[("bank_row", "b2")]["related_txn_ids"] == []
