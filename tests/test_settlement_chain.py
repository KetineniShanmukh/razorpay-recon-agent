"""Tests for the hop B / hop C data generator. Most invariants run across many
seeds: a generator bug that only shows up on unlucky data would otherwise
quietly corrupt the answer key the whole evaluation is scored against."""

import random
from datetime import date, datetime, timezone

import pytest

from src.ingest.rate_card import expected_fee
from src.ingest.razorpay_style_generator import generate_payments
from src.ingest.settlement_chain import _settle, build_settlement_chain

SEEDS = range(12)


def _paise(rupees: float) -> int:
    return int(round(rupees * 100))


def _chain(seed: int, n: int = 80) -> dict:
    return build_settlement_chain(generate_payments(n=n, seed=seed), seed=seed)


@pytest.mark.parametrize("seed", SEEDS)
def test_every_settlement_equals_the_sum_of_its_recon_lines(seed):
    chain = _chain(seed)
    lines_by_settlement: dict[str, list[dict]] = {}
    for row in chain["settlement_recon"]:
        lines_by_settlement.setdefault(row["settlement_id"], []).append(row)

    for s in chain["settlements"]:
        lines = lines_by_settlement[s["id"]]
        assert s["amount"] > 0, "a settlement must never be zero or negative"
        assert s["fees"] == sum(r["fee"] for r in lines)
        assert s["tax"] == sum(r["tax"] for r in lines)
        assert s["amount"] == sum(r["credit"] - r["debit"] for r in lines) - s["fees"] - s["tax"]


@pytest.mark.parametrize("seed", SEEDS)
def test_every_item_is_settled_once_or_accounted_for_in_ground_truth(seed):
    chain = _chain(seed)
    hop_b = chain["ground_truth"]["hop_b"]
    recon_ids = [r["entity_id"] for r in chain["settlement_recon"]]
    assert len(recon_ids) == len(set(recon_ids)), "an item was paid out twice"

    pending = set(hop_b["pending_negative_balance_ids"])
    on_hold = set(hop_b["unsettled_payment_ids"])
    for p in chain["payments"]:
        if not p["captured"]:
            assert p["id"] not in recon_ids, "a failed payment was settled"
        elif p["id"] in on_hold:
            assert p["id"] not in recon_ids, "an on-hold payment was settled"
        else:
            assert p["id"] in recon_ids or p["id"] in pending

    for item_id in [r["id"] for r in chain["refunds"]] + [a["id"] for a in chain["adjustments"]]:
        assert item_id in recon_ids or item_id in pending


@pytest.mark.parametrize("seed", SEEDS)
def test_only_ground_truth_overcharges_deviate_from_the_rate_card(seed):
    chain = _chain(seed)
    overcharged = {o["payment_id"]: o for o in chain["ground_truth"]["hop_b"]["fee_overcharges"]}
    assert overcharged, "every dataset should contain at least one overcharge"

    for p in chain["payments"]:
        if not p["captured"]:
            continue
        allowed_fee, allowed_tax = expected_fee(p["method"], p["amount"])
        if p["id"] in overcharged:
            assert p["fee"] > allowed_fee
            assert overcharged[p["id"]]["expected_fee"] == allowed_fee
        else:
            assert (p["fee"], p["tax"]) == (allowed_fee, allowed_tax)


@pytest.mark.parametrize("seed", SEEDS)
def test_hop_b_breaks_never_overlap(seed):
    hop_b = _chain(seed)["ground_truth"]["hop_b"]
    overcharged = {o["payment_id"] for o in hop_b["fee_overcharges"]}
    on_hold = set(hop_b["unsettled_payment_ids"])
    charged_back = {c["payment_id"] for c in hop_b["chargebacks"]}
    assert not (overcharged & on_hold or overcharged & charged_back or on_hold & charged_back)


@pytest.mark.parametrize("seed", SEEDS)
def test_bank_rows_match_their_settlements_per_noise_type(seed):
    chain = _chain(seed)
    settlements = {s["id"]: s for s in chain["settlements"]}
    bank = {r["txn_id"]: r for r in chain["bank_statement"]}
    hop_c = chain["ground_truth"]["hop_c"]

    truth_ids = [t["settlement_id"] for t in hop_c["settlements"]]
    assert sorted(truth_ids) == sorted(settlements), "every settlement needs exactly one hop C verdict"

    rows_by_txn = {r["txn_id"]: r for r in hop_c["bank_rows"]}
    for t in hop_c["settlements"]:
        s = settlements[t["settlement_id"]]
        if t["noise"] == "missing_credit":
            assert t["bank_txn_id"] is None
            continue

        row = bank[t["bank_txn_id"]]
        row_truth = rows_by_txn[row["txn_id"]]
        group = row_truth["settlement_ids"]
        assert row_truth["kind"] == "settlement_credit"
        assert t["settlement_id"] in group
        charge = row_truth["deducted_charge_paise"]
        assert _paise(row["credit"]) == sum(settlements[g]["amount"] for g in group) - charge
        assert (charge > 0) == t["noise"].endswith("net_of_charge")

        settled_on = datetime.fromtimestamp(s["created_at"], tz=timezone.utc).date()
        credited_on = date.fromisoformat(row["txn_date"])
        if t["noise"] == "clean":
            assert s["utr"] in row["narration"] and credited_on == settled_on
        elif t["noise"] == "utr_missing":
            assert not any(ch.isdigit() for ch in row["narration"])
        elif t["noise"] == "utr_truncated":
            assert s["utr"] not in row["narration"] and row["narration"][-5:] in s["utr"]
        elif t["noise"] in ("clubbed_credit", "clubbed_net_of_charge"):
            assert 2 <= len(group) <= 3 and s["utr"] not in row["narration"]
        elif t["noise"] == "credit_net_of_charge":
            assert len(group) == 1 and not any(ch.isdigit() for ch in row["narration"])
        elif t["noise"] == "delayed_credit":
            assert 4 <= (credited_on - settled_on).days <= 8
        elif t["noise"] == "reversed_recredit":
            # The real credit carries no UTR and arrives after the bounced one was returned.
            assert not any(ch.isdigit() for ch in row["narration"])
            [bounced] = [b for b in hop_c["bank_rows"]
                         if b["kind"] == "reversed_credit" and b["settlement_ids"] == [s["id"]]]
            [returned] = [b for b in hop_c["bank_rows"] if b["linked_txn_id"] == bounced["txn_id"]]
            assert s["utr"] in bank[bounced["txn_id"]]["narration"]
            assert bank[returned["txn_id"]]["debit"] == bank[bounced["txn_id"]]["credit"] == row["credit"]
            assert bank[bounced["txn_id"]]["txn_date"] < bank[returned["txn_id"]]["txn_date"] < row["txn_date"]


@pytest.mark.parametrize("seed", SEEDS)
def test_bank_charges_link_to_a_same_day_credit_and_unrelated_rows_link_to_nothing(seed):
    chain = _chain(seed)
    bank = {r["txn_id"]: r for r in chain["bank_statement"]}
    for t in chain["ground_truth"]["hop_c"]["bank_rows"]:
        if t["kind"] == "bank_charge":
            charge, credit = bank[t["txn_id"]], bank[t["linked_txn_id"]]
            assert charge["debit"] > 0 and credit["credit"] > 0
            assert charge["txn_date"] == credit["txn_date"]
        elif t["kind"] == "unrelated_credit":
            assert t["settlement_ids"] == [] and t["linked_txn_id"] is None
        elif t["kind"] == "reversal_debit":
            assert bank[t["txn_id"]]["debit"] == bank[t["linked_txn_id"]]["credit"]


@pytest.mark.parametrize("seed", SEEDS)
def test_running_balance_is_consistent(seed):
    rows = _chain(seed)["bank_statement"]
    balance = 250_000.00
    for r in rows:
        balance = round(balance + r["credit"] - r["debit"], 2)
        assert r["balance"] == balance


def test_same_seed_gives_identical_output():
    assert _chain(5) == _chain(5)


def test_every_hop_c_noise_type_appears_across_seeds():
    seen = {t["noise"] for seed in range(30) for t in _chain(seed)["ground_truth"]["hop_c"]["settlements"]}
    assert seen == {
        "clean", "utr_missing", "utr_truncated", "clubbed_credit", "clubbed_net_of_charge",
        "credit_net_of_charge", "delayed_credit", "missing_credit", "bank_charge", "reversed_recredit",
    }


# --- Hand-built cases for the payout netting rules -------------------------

def _ts(day: int) -> int:
    return int(datetime(2026, 1, day, 12, tzinfo=timezone.utc).timestamp())


def _payment(pid: str, day: int, amount: int) -> dict:
    fee = amount * 2 // 100
    return {
        "id": pid, "captured": True, "status": "captured", "amount": amount,
        "fee": fee, "tax": fee * 18 // 100, "description": f"Payment {pid}", "created_at": _ts(day),
    }


def _refund(rid: str, payment_id: str, day: int, amount: int) -> dict:
    return {"id": rid, "payment_id": payment_id, "amount": amount, "created_at": _ts(day)}


def test_refund_is_deducted_and_gateway_keeps_its_fee():
    payments = [_payment("pay_a", 1, 100_000), _payment("pay_b", 1, 50_000)]
    refunds = [_refund("rfnd_b", "pay_b", 1, 50_000)]
    [s], _, pending = _settle(payments, refunds, [], set(), random.Random(0))
    # Gross 150,000 - fees 3,000 - GST 540 - refund 50,000. pay_b's fee
    # (1,000 + 180 GST) is still deducted: Razorpay keeps it on a refund.
    assert s["amount"] == 150_000 - 3_000 - 540 - 50_000
    assert pending == []


def test_refund_only_day_rolls_into_next_payout_instead_of_going_negative():
    payments = [_payment("pay_a", 1, 40_000), _payment("pay_b", 3, 100_000)]
    refunds = [_refund("rfnd_a", "pay_a", 2, 40_000)]  # day 2 has nothing but a refund
    settlements, recon, _ = _settle(payments, refunds, [], set(), random.Random(0))

    assert len(settlements) == 2, "day 2 should be absorbed into day 3's payout"
    day3 = settlements[1]
    assert day3["amount"] == -40_000 + (100_000 - 2_000 - 360)
    assert {r["entity_id"] for r in recon if r["settlement_id"] == day3["id"]} == {"rfnd_a", "pay_b"}


def test_deficit_after_the_last_day_stays_pending():
    payments = [_payment("pay_a", 1, 100_000)]
    refunds = [_refund("rfnd_x", "pay_a", 5, 60_000)]
    settlements, _, pending = _settle(payments, refunds, [], set(), random.Random(0))
    assert len(settlements) == 1
    assert pending == ["rfnd_x"]


def test_on_hold_payment_is_never_paid_out():
    payments = [_payment("pay_a", 1, 100_000), _payment("pay_held", 1, 70_000)]
    settlements, recon, _ = _settle(payments, [], [], {"pay_held"}, random.Random(0))
    assert "pay_held" not in {r["entity_id"] for r in recon}
    assert settlements[0]["amount"] == 100_000 - 2_000 - 360
