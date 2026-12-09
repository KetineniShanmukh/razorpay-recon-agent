"""Tests for the held-out bank statement formats."""

import re

import pytest

from src.ingest.bank_formats import FORMATS, HELD_OUT_FORMATS, ABBREVIATED_WIDTH, parse_dev_row, render_statement
from src.ingest.razorpay_style_generator import generate_payments
from src.ingest.settlement_chain import build_settlement_chain
from src.matching.evaluate import evaluate_hop_c
from src.matching.hop_c import reconcile_hop_c
from src.matching.hop_c_v2 import reconcile_hop_c_v2


@pytest.fixture(scope="module")
def chains():
    return [build_settlement_chain(generate_payments(n=80, seed=s), seed=s) for s in range(10)]


@pytest.mark.parametrize("fmt", FORMATS)
def test_only_the_wording_changes(chains, fmt):
    for c in chains:
        before = c["bank_statement"]
        after = render_statement(before, fmt)
        keep = ("txn_id", "txn_date", "value_date", "credit", "debit", "balance")
        assert [{k: r[k] for k in keep} for r in after] == [{k: r[k] for k in keep} for r in before]
        assert all("ref_no" in r for r in after)


def test_every_dev_row_is_understood(chains):
    kinds = {parse_dev_row(r)["kind"] for c in chains for r in c["bank_statement"]}
    assert kinds == {"gateway_credit", "gateway_bulk", "return", "charge", "interest", "other_credit"}


def test_utr_survives_each_format_exactly_where_designed(chains):
    for c in chains:
        dev = c["bank_statement"]
        for fmt in HELD_OUT_FORMATS:
            for d, r in zip(dev, render_statement(dev, fmt)):
                e = parse_dev_row(d)
                if e["kind"] not in ("gateway_credit", "return") or not e["utr"]:
                    continue
                if fmt == "ref_column":
                    assert r["ref_no"] == e["utr"] and not re.search(r"\d", r["narration"])
                else:
                    assert e["utr"] in r["narration"]


def test_abbreviated_is_cut_to_a_fixed_width_and_keeps_the_gateway_name(chains):
    rows = render_statement(chains[0]["bank_statement"], "abbreviated")
    assert max(len(r["narration"]) for r in rows) <= ABBREVIATED_WIDTH
    gw = [r for r, d in zip(rows, chains[0]["bank_statement"]) if parse_dev_row(d)["kind"].startswith("gateway")]
    assert all("RAZORPAY" in r["narration"] for r in gw)


def test_unknown_format_or_narration_is_refused():
    with pytest.raises(ValueError):
        render_statement([], "mt940")
    with pytest.raises(ValueError):
        parse_dev_row({"narration": "SOMETHING NEW"})


# Measured 2026-12-09 on 40 seeds with frozen rules (predictions in a14af4a).
# 10 seeds here to keep CI fast; the 40-seed figures live in PROGRESS.md.
@pytest.mark.parametrize("fmt,fn,wrong_reversals_only", [
    ("star", reconcile_hop_c_v2, False),
    ("abbreviated", reconcile_hop_c_v2, True),
    ("ref_column", reconcile_hop_c_v2, True),
])
def test_v2_on_held_out_formats_loses_only_the_reversal_traps(chains, fmt, fn, wrong_reversals_only):
    for c in chains:
        scored = evaluate_hop_c(fn(c["settlements"], render_statement(c["bank_statement"], fmt)), c["ground_truth"])
        lost = {nt for nt, d in scored["by_noise"].items() if d["correct"] < d["total"]}
        assert lost <= ({"reversed_recredit"} if wrong_reversals_only else set())


def test_v1_loses_delayed_credits_when_the_utr_leaves_the_narration(chains):
    lost = {"dev": 0, "ref_column": 0}
    for c in chains:
        for fmt in lost:
            scored = evaluate_hop_c(reconcile_hop_c(c["settlements"], render_statement(c["bank_statement"], fmt)),
                                    c["ground_truth"])
            d = scored["by_noise"].get("delayed_credit", {"total": 0, "correct": 0})
            lost[fmt] += d["total"] - d["correct"]
    assert lost["dev"] == 0 and lost["ref_column"] > 0
