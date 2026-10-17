"""CLI entry point: generate the full synthetic dataset - payments, noisy
internal ledger, refunds, settlements, settlement recon report, bank
statement, rate card, and the ground-truth answer keys - write it to
data/generated/, and print a summary.

Run from the project root:
    python -m src.ingest.generate_data
"""

import argparse
import json
from pathlib import Path

import pandas as pd

from src.ingest.rate_card import GST_ON_FEE, RATE_CARD_PCT
from src.ingest.razorpay_style_generator import generate_payments
from src.ingest.settlement_chain import build_settlement_chain
from src.ingest.synthetic_ledger import generate_ledger

OUTPUT_DIR = Path("data/generated")


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate synthetic reconciliation data.")
    parser.add_argument("-n", "--num-transactions", type=int, default=80)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--extra-ledger-only", type=int, default=4)
    parser.add_argument("--unrelated-bank-credits", type=int, default=3)
    args = parser.parse_args()

    raw_payments = generate_payments(n=args.num_transactions, seed=args.seed)
    # The chain applies fee overcharges to payments, so the ledger must be
    # built from the chain's copy for the two to agree.
    chain = build_settlement_chain(raw_payments, seed=args.seed, unrelated_credits=args.unrelated_bank_credits)
    payments = chain["payments"]
    ledger_rows, ground_truth = generate_ledger(
        payments, seed=args.seed, extra_ledger_only_rows=args.extra_ledger_only
    )

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    payments_df = pd.DataFrame(payments)
    settlements_df = pd.DataFrame(chain["settlements"])
    ledger_df = pd.DataFrame(ledger_rows)
    truth_df = pd.DataFrame(ground_truth["ledger_truth"])

    payments_df.to_csv(OUTPUT_DIR / "payments.csv", index=False)
    settlements_df.to_csv(OUTPUT_DIR / "settlements.csv", index=False)
    ledger_df.to_csv(OUTPUT_DIR / "internal_ledger.csv", index=False)
    truth_df.to_csv(OUTPUT_DIR / "ground_truth.csv", index=False)
    pd.Series(ground_truth["unmatched_payment_ids"], name="payment_id").to_csv(
        OUTPUT_DIR / "ground_truth_unmatched_payments.csv", index=False
    )
    pd.DataFrame(chain["refunds"]).to_csv(OUTPUT_DIR / "refunds.csv", index=False)
    pd.DataFrame(chain["settlement_recon"]).to_csv(OUTPUT_DIR / "settlement_recon.csv", index=False)
    pd.DataFrame(chain["bank_statement"]).to_csv(OUTPUT_DIR / "bank_statement.csv", index=False)
    (OUTPUT_DIR / "fee_rate_card.json").write_text(
        json.dumps({"fee_pct_by_method": RATE_CARD_PCT, "gst_on_fee": GST_ON_FEE}, indent=2)
    )
    (OUTPUT_DIR / "ground_truth_3way.json").write_text(json.dumps(chain["ground_truth"], indent=2))

    print(f"Payments (synthetic, Razorpay-schema): {len(payments_df)}  -> {OUTPUT_DIR / 'payments.csv'}")
    print(f"Settlements (synthetic, Razorpay-schema): {len(settlements_df)}  -> {OUTPUT_DIR / 'settlements.csv'}")
    print(f"Internal ledger rows: {len(ledger_df)}  -> {OUTPUT_DIR / 'internal_ledger.csv'}")
    print(f"Ground truth rows:    {len(truth_df)}  -> {OUTPUT_DIR / 'ground_truth.csv'}")
    print(f"Payments with NO ledger row at all: {len(ground_truth['unmatched_payment_ids'])}")
    print(f"Refunds: {len(chain['refunds'])}  Recon rows: {len(chain['settlement_recon'])}  "
          f"Bank statement rows: {len(chain['bank_statement'])}")
    print()
    print("Noise type breakdown (ledger rows, hop A):")
    print(truth_df["noise_type"].value_counts().to_string())

    hop_b = chain["ground_truth"]["hop_b"]
    print()
    print("Hop B breaks (payments <-> settlements):")
    print(f"  fee_overcharge:    {len(hop_b['fee_overcharges'])}")
    print(f"  unsettled_payment: {len(hop_b['unsettled_payment_ids'])}")
    print(f"  chargeback:        {len(hop_b['chargebacks'])}")
    print(f"  (refund deductions, expected: {len(hop_b['refund_ids'])}; "
          f"pending on negative balance: {len(hop_b['pending_negative_balance_ids'])})")

    hop_c = chain["ground_truth"]["hop_c"]
    print()
    print("Hop C noise (settlements <-> bank):")
    print(pd.Series([t["noise"] for t in hop_c["settlements"]]).value_counts().to_string())
    kinds = pd.Series([r["kind"] for r in hop_c["bank_rows"]]).value_counts()
    print(f"  bank rows by kind: {kinds.to_dict()}")


if __name__ == "__main__":
    main()
