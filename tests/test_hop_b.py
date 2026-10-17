"""Tests for hop B (payments <-> settlements) rules and scoring."""

import copy
from datetime import datetime, timezone

import pytest

from src.ingest.razorpay_style_generator import DEFAULT_START_DATE, generate_payments
from src.ingest.settlement_chain import build_settlement_chain
from src.matching.evaluate import evaluate_hop_b
from src.matching.hop_b import reconcile_hop_b


def _chain(seed: int) -> dict:
    return build_settlement_chain(generate_payments(n=80, seed=seed), seed=seed)


def _run(chain: dict) -> dict:
    return reconcile_hop_b(chain["payments"], chain["refunds"], chain["settlements"], chain["settlement_recon"])


def _of_type(out: dict, type_: str) -> list[dict]:
    return [f for f in out["findings"] if f["type"] == type_]


@pytest.mark.parametrize("seed", range(15))
def test_hop_b_finds_every_injected_break_with_no_false_alarms(seed):
    chain = _chain(seed)
    scored = evaluate_hop_b(_run(chain)["findings"], chain["ground_truth"])
    assert scored["mistakes"] == []


def test_every_finding_explains_itself_and_states_money_at_stake():
    out = _run(_chain(3))
    assert out["findings"]
    for f in out["findings"]:
        assert f["explanation"] and f["severity"] in ("break", "expected")
        assert isinstance(f["amount_paise"], int)


def test_overcharge_is_caught_even_before_the_payment_is_paid_out():
    # Regression: the first version only checked fees inside the recon
    # report, so an overcharged payment still waiting for its payout slipped
    # through (seed 7 in a 40-seed sweep). The gateway fixes its fee at
    # capture, so the check now reads the Payment entity itself.
    chain = _chain(0)
    payment = next(p for p in chain["payments"] if p["captured"] and p["method"] == "card")
    chain["settlement_recon"] = [r for r in chain["settlement_recon"] if r["entity_id"] != payment["id"]]
    payment["fee"] += 5_000
    flagged = {f["payment_id"] for f in _of_type(_run(chain), "fee_overcharge")}
    assert payment["id"] in flagged


def test_tampered_payout_amount_is_flagged():
    chain = _chain(1)
    chain["settlements"][0]["amount"] -= 1_234
    [f] = _of_type(_run(chain), "settlement_total_mismatch")
    assert f["settlement_id"] == chain["settlements"][0]["id"]
    assert f["amount_paise"] == -1_234


def test_payout_deducting_a_different_fee_than_the_payment_record_is_flagged():
    chain = _chain(1)
    line = next(r for r in chain["settlement_recon"] if r["type"] == "payment")
    line["fee"] += 100
    flagged = _of_type(_run(chain), "settlement_total_mismatch")
    assert any(f["entity_id"] == line["entity_id"] for f in flagged)


def test_recon_item_we_have_no_record_of_is_flagged():
    chain = _chain(2)
    stray = copy.deepcopy(next(r for r in chain["settlement_recon"] if r["type"] == "payment"))
    stray["entity_id"] = stray["payment_id"] = "pay_NOTOURS000000"
    chain["settlement_recon"].append(stray)
    assert [f["entity_id"] for f in _of_type(_run(chain), "unknown_recon_item")] == ["pay_NOTOURS000000"]


def test_refund_never_deducted_from_a_due_payout_is_a_break():
    chain = _chain(4)
    settled_refund = next(r for r in chain["settlement_recon"] if r["type"] == "refund")
    chain["settlement_recon"].remove(settled_refund)
    flagged = {f["entity_id"] for f in _of_type(_run(chain), "unsettled_refund")}
    assert settled_refund["entity_id"] in flagged


def test_failed_payments_are_ignored():
    chain = _chain(5)
    failed_ids = {p["id"] for p in chain["payments"] if not p["captured"]}
    assert failed_ids
    assert not failed_ids & {f["entity_id"] for f in _run(chain)["findings"]}


def test_scorer_reports_misses_and_false_alarms():
    chain = _chain(6)
    findings = _run(chain)["findings"]
    dropped = next(f for f in findings if f["type"] == "fee_overcharge")
    findings = [f for f in findings if f is not dropped]
    findings.append({**dropped, "type": "unsettled_payment", "payment_id": "pay_FAKE", "entity_id": "pay_FAKE"})

    mistakes = evaluate_hop_b(findings, chain["ground_truth"])["mistakes"]
    assert {"type": "fee_overcharge", "id": dropped["payment_id"], "error": "missed"} in mistakes
    assert {"type": "unsettled_payment", "id": "pay_FAKE", "error": "false_alarm"} in mistakes


def test_payment_dates_do_not_depend_on_when_the_generator_runs():
    # Regression: the start date used to be "30 days before now", so the
    # same seed grouped into different daily payouts on different days.
    payments = generate_payments(n=50, seed=9)
    days = {datetime.fromtimestamp(p["created_at"], tz=timezone.utc).date() for p in payments}
    assert min(days) >= DEFAULT_START_DATE.date()
    assert max(days) < datetime(2026, 10, 1, tzinfo=timezone.utc).date()
