"""Guards the frozen benchmark.

The agent (stage 3) gets scored against data from these generators. If the
noise mix or the generator code changed while the agent was being built, its
score could be quietly tuned upward, which is the "suspicious 100%" trap
again. These tests fail on ANY change to the generated data.

Changing the benchmark on purpose is allowed, but it has to be deliberate:
update the constants and fingerprint below, record the date and reason in
PROGRESS.md, and re-measure every system (rules, single-prompt LLM, agent) on
the new data.
"""

import hashlib
import json

from src.ingest import settlement_chain, synthetic_ledger
from src.ingest.razorpay_style_generator import generate_payments
from src.ingest.settlement_chain import build_settlement_chain
from src.ingest.synthetic_ledger import generate_ledger

FROZEN_ON = "2026-10-18"

FROZEN_BANK_NOISE_WEIGHTS = {
    "clean": 0.40,
    "utr_missing": 0.17,
    "utr_truncated": 0.08,
    "clubbed_credit": 0.07,
    "clubbed_net_of_charge": 0.06,
    "credit_net_of_charge": 0.06,
    "delayed_credit": 0.05,
    "missing_credit": 0.04,
    "bank_charge": 0.03,
    "reversed_recredit": 0.04,
}

# sha256 over payments, refunds, adjustments, settlements, recon, bank
# statement, ledger and every answer key for seeds 0-4 (n=80).
FROZEN_FINGERPRINT = "8809e73093c25738fe08762d67b31b5462609678f0c49ee52ffe4986d5710342"


def test_hop_c_noise_mix_is_frozen():
    assert settlement_chain.BANK_NOISE_WEIGHTS == FROZEN_BANK_NOISE_WEIGHTS
    assert abs(sum(FROZEN_BANK_NOISE_WEIGHTS.values()) - 1.0) < 1e-9


def test_hop_a_and_hop_b_rates_are_frozen():
    assert synthetic_ledger.NOISE_WEIGHTS["large_date_drift"] == 0.05
    assert (settlement_chain.OVERCHARGE_RATE, settlement_chain.HOLD_RATE, settlement_chain.CHARGEBACK_RATE) == (
        0.05, 0.03, 0.03,
    )


def test_generated_benchmark_data_is_byte_for_byte_unchanged():
    digest = hashlib.sha256()
    for seed in range(5):
        chain = build_settlement_chain(generate_payments(n=80, seed=seed), seed=seed)
        ledger, truth = generate_ledger(chain["payments"], seed=seed)
        digest.update(json.dumps(chain, sort_keys=True).encode())
        digest.update(json.dumps([ledger, truth], sort_keys=True).encode())
    assert digest.hexdigest() == FROZEN_FINGERPRINT, (
        f"Benchmark data changed since it was frozen on {FROZEN_ON}. If deliberate, see this file's docstring."
    )


# Rule baselines frozen 2026-12-09, BEFORE any held-out bank format existed
# (docs/THREE_WAY_PLAN.md, "Revised evaluation design"). The held-out test is
# only fair if the rules can't be adjusted after seeing the held-out formats,
# so any edit to these files fails here. Line endings are normalised so the
# hash is the same on Windows checkouts and Linux CI.
RULES_FROZEN_ON = "2026-12-09"
FROZEN_RULE_SOURCES = {
    "src/matching/hop_c.py": "63dc04457f69c69514ff160f7c83a1f5e75e7ee6ccb9b0c9f0536d4c3956158a",
    "src/matching/hop_c_v2.py": "6aa5e30e929a7d576bb214403e390baaca956e8200f66c1fd0a665cefcb238ab",
    # Held-out formats, frozen 2026-12-09 after the rules were measured on them and BEFORE
    # any agent code, so the formats can't be adjusted after seeing the agent's results.
    "src/ingest/bank_formats.py": "9ddafb0038b550cb02cac4464bbd1ad87f1c2b24dbf527c2bab584381a1cf0fc",
    # Job-2 baseline (classifier + templates) and the action verifier, frozen 2026-12-09 BEFORE any
    # agent code: loosening or tightening the verifier after seeing agent mistakes would bias the result.
    "src/exceptions/hop_c_classifier.py": "69e0b71d09a9585cd9001318589e6bc41dcf569495e38376f8778b58ef6d6cee",
    "src/agent/rules_followup.py": "5b884abd1aeb3019722ec8021b1a6bc291950b9831f629a70364eb19c0a0af84",
    "src/agent/books.py": "d48303caabd96abc8ad36a3c979d76461b2126803aac7d5dfc82d5b0a562b0ff",
}


def test_rule_baselines_are_frozen_before_the_held_out_test():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    for path, frozen in FROZEN_RULE_SOURCES.items():
        source = (root / path).read_text(encoding="utf-8").replace("\r\n", "\n")
        assert hashlib.sha256(source.encode()).hexdigest() == frozen, (
            f"{path} changed after the rules were frozen on {RULES_FROZEN_ON}. The held-out comparison "
            f"is only fair if the rules are never tuned after the held-out formats exist."
        )
