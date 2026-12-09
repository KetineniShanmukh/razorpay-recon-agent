"""Tests for the books: the verifier every system's actions must pass."""

from datetime import datetime, timezone

import pytest

from src.agent.books import Books
from src.agent.rules_followup import propose_actions
from src.exceptions.hop_c_classifier import classify_hop_c
from src.ingest.razorpay_style_generator import generate_payments
from src.ingest.settlement_chain import build_settlement_chain
from src.matching.evaluate import evaluate_end_state, expected_end_state
from src.matching.hop_c_v2 import reconcile_hop_c_v2

NO_MATCHES = {"matches": []}


def _setl(sid, day, amount_paise):
    return {"id": sid, "amount": amount_paise, "utr": "1" * 12,
            "created_at": int(datetime(2026, 9, day, tzinfo=timezone.utc).timestamp())}


def _row(txn_id, day, credit=0.0, debit=0.0):
    return {"txn_id": txn_id, "txn_date": f"2026-09-{day:02d}", "narration": "X", "credit": credit, "debit": debit}


def _books(settlements, rows, matches=None):
    return Books(settlements, rows, {"matches": matches or []})


def _rejected(books, action, because):
    before = books.state()
    entry = books.apply(action)
    assert not entry["ok"] and because in entry["reason"], entry
    assert books.state() == before, "a rejected action must change nothing"


def test_match_accepts_exact_and_short_by_a_charge():
    b = _books([_setl("s1", 3, 1_000_000), _setl("s2", 3, 500_000)], [_row("b1", 3, 9_988.20), _row("b2", 4, 5_000.00)])
    assert b.apply({"type": "match", "settlement_ids": ["s1"], "txn_id": "b1"})["ok"]
    assert b.apply({"type": "match", "settlement_ids": ["s2"], "txn_id": "b2"})["ok"]
    assert b.journal == [{"txn_id": "b1", "lines": [{"account": "bank_charges", "debit": 1180},
                                                    {"account": "gateway_receivable", "credit": 1180}]}]
    assert b.journal_balanced()


@pytest.mark.parametrize("credit,day,because", [
    (9_900.00, 3, "allowed gap"),        # Rs.100 short: more than a bank charge
    (10_000.01, 3, "allowed gap"),       # credit bigger than the payout
    (10_000.00, 15, "days after"),       # 12 days late
    (10_000.00, 2, "days after"),        # before the payout
])
def test_match_rejects_wrong_amounts_and_dates(credit, day, because):
    _rejected(_books([_setl("s1", 3, 1_000_000)], [_row("b1", day, credit)]),
              {"type": "match", "settlement_ids": ["s1"], "txn_id": "b1"}, because)


def test_nothing_can_be_claimed_twice():
    b = _books([_setl("s1", 3, 1_000_000)], [_row("b1", 3, 10_000.00), _row("b2", 4, 10_000.00)])
    assert b.apply({"type": "match", "settlement_ids": ["s1"], "txn_id": "b1"})["ok"]
    _rejected(b, {"type": "match", "settlement_ids": ["s1"], "txn_id": "b2"}, "not open")
    _rejected(b, {"type": "book_journal", "txn_id": "b1", "account": "suspense_receipt"}, "not open")


def test_repoint_needs_a_real_return_and_an_exact_recredit():
    s = [_setl("s1", 3, 1_000_000)]
    rows = [_row("b1", 3, 10_000.00), _row("r1", 4, debit=10_000.00), _row("r2", 4, debit=9_000.00),
            _row("b2", 8, 10_000.00), _row("b3", 8, 9_990.00)]
    match = [{"txn_id": "b1", "settlement_ids": ["s1"]}]
    ok = {"type": "repoint_match", "settlement_id": "s1", "from_txn": "b1", "return_txn": "r1", "to_txn": "b2"}
    _rejected(_books(s, rows, match), {**ok, "return_txn": "r2"}, "not a later debit")
    _rejected(_books(s, rows, match), {**ok, "to_txn": "b3"}, "not a later credit")
    b = _books(s, rows, match)
    assert b.apply(ok)["ok"]
    assert b.payout["s1"] == {"status": "matched", "txn_id": "b2"}
    assert b.row["b1"] == {"status": "returned_pair", "pair": "r1"}


def test_dispute_is_refused_while_the_money_could_be_in_the_statement():
    b = _books([_setl("s1", 3, 1_000_000)], [_row("b1", 5, 9_976.40)])
    _rejected(b, {"type": "raise_dispute", "settlement_id": "s1"}, "could be this payout")
    assert b.apply({"type": "book_journal", "txn_id": "b1", "account": "suspense_receipt"})["ok"]
    assert b.apply({"type": "raise_dispute", "settlement_id": "s1"})["ok"]


def test_journal_side_must_fit_the_account():
    b = _books([], [_row("c1", 3, 120.00), _row("d1", 3, debit=11.80)])
    _rejected(b, {"type": "book_journal", "txn_id": "c1", "account": "bank_charges"}, "not a debit")
    _rejected(b, {"type": "book_journal", "txn_id": "d1", "account": "interest_income"}, "not a credit")
    _rejected(b, {"type": "book_journal", "txn_id": "d1", "account": "misc"}, "unknown account")
    assert b.apply({"type": "book_journal", "txn_id": "d1", "account": "bank_charges"})["ok"]
    assert b.journal_balanced()


@pytest.mark.parametrize("action,because", [
    ({"type": "delete_row", "txn_id": "b1"}, "unknown action"),
    ({"type": "match", "txn_id": "b1"}, "malformed"),
    ({"type": "match", "settlement_ids": ["nope"], "txn_id": "b1"}, "no payout"),
    ({"type": "escalate", "item": "b1"}, "needs a reason"),
])
def test_bad_or_malformed_actions_are_rejected_not_crashes(action, because):
    _rejected(_books([_setl("s1", 3, 1_000_000)], [_row("b1", 3, 10_000.00)]), action, because)


@pytest.mark.parametrize("seed", range(8))
def test_expected_end_state_scores_perfect_and_the_baseline_reaches_it_on_dev(seed):
    chain = build_settlement_chain(generate_payments(n=80, seed=seed), seed=seed)
    truth, dev = chain["ground_truth"], chain["bank_statement"]
    assert evaluate_end_state(expected_end_state(truth, dev), truth, dev)["accuracy"] == 1.0

    out = reconcile_hop_c_v2(chain["settlements"], dev)
    b = Books(chain["settlements"], dev, out)
    for a in propose_actions(b, classify_hop_c(chain["settlements"], dev, out)):
        assert b.apply(a)["ok"]
    scored = evaluate_end_state(b.state(), truth, dev)
    assert (scored["accuracy"], scored["wrong"]) == (1.0, 0)
    assert b.journal_balanced()


def test_an_action_that_fails_halfway_is_rolled_back():
    from src.agent.books import Rejected

    class HalfwayBooks(Books):
        def _escalate(self, a):   # writes first, then fails - no real action does this today
            self.payout["s1"] = {"status": "disputed"}
            self.journal.append({"txn_id": "b1", "lines": []})
            raise Rejected("failed halfway")

    b = HalfwayBooks([_setl("s1", 3, 1_000_000)], [_row("b1", 3, 10_000.00)], NO_MATCHES)
    _rejected(b, {"type": "escalate", "item": "s1", "reason": "x"}, "failed halfway")
    assert b.journal == []
