"""Generates synthetic Payments data shaped exactly like Razorpay's real
Payment entity. (Refunds, settlements, the settlement recon report and the
bank statement are built downstream in settlement_chain.py.)

This project does not call the live Razorpay API — a real dashboard account
needs PAN-based KYC, which isn't available here. Instead, this module
produces data with the same field names and structure as Razorpay's actual
Payments and Settlements API responses (see razorpay.com/docs/api/payments/
and /settlements/), generated locally. The buildathon brief explicitly
allows a "50+ record batch of synthetic data," so this is within spec —
it's described honestly as synthetic throughout the project, styled after
the real schema rather than fetched live.

Field names intentionally match the real API so the rest of the pipeline
(matching engine, dashboard) would need no changes if real API data were
ever substituted in.
"""

import random
import string
from datetime import datetime, timedelta, timezone

from faker import Faker

from src.ingest.rate_card import expected_fee

DEFAULT_START_DATE = datetime(2026, 9, 1, tzinfo=timezone.utc)
METHODS = ["card", "upi", "netbanking", "wallet"]
# Weighted so most payments succeed, some fail/refund, like a real gateway.
STATUSES = ["captured", "captured", "captured", "captured", "failed", "refunded"]
BANKS = ["HDFC", "ICICI", "SBI", "AXIS", "KOTAK"]
WALLETS = ["paytm", "phonepe", "amazonpay", "mobikwik"]
UPI_HANDLES = ["okhdfcbank", "oksbi", "okicici", "okaxis", "ybl", "paytm"]
FAILURE_REASONS = [
    ("BAD_REQUEST_ERROR", "Payment failed due to insufficient funds"),
    ("GATEWAY_ERROR", "Card was declined by the issuing bank"),
    ("BAD_REQUEST_ERROR", "Payment failed due to incorrect OTP"),
]


def _random_id(prefix: str, length: int = 14) -> str:
    chars = string.ascii_letters + string.digits
    return prefix + "".join(random.choices(chars, k=length))


def _method_specific_fields(method: str, fake: Faker) -> dict:
    """Only one of card_id/bank/wallet/vpa is populated, matching the real API
    (Razorpay sets the field for whichever method was used, nulls the rest)."""
    fields = {"card_id": None, "bank": None, "wallet": None, "vpa": None}
    if method == "card":
        fields["card_id"] = _random_id("card_")
    elif method == "netbanking":
        fields["bank"] = random.choice(BANKS)
    elif method == "wallet":
        fields["wallet"] = random.choice(WALLETS)
    elif method == "upi":
        fields["vpa"] = f"{fake.user_name()}@{random.choice(UPI_HANDLES)}"
    return fields


def generate_payments(n: int = 80, start_date: datetime | None = None, seed: int = 42) -> list[dict]:
    """Generate n synthetic payments matching Razorpay's real Payment entity shape.

    Amount is in paise (integer) and created_at is a Unix timestamp (integer
    seconds), both matching Razorpay's real API conventions.
    """
    random.seed(seed)
    fake = Faker()
    Faker.seed(seed)

    # Fixed default, not "30 days before now": with a moving start, the same
    # seed produced different calendar days on different runs, which changed
    # how payments group into daily payouts and made results unreproducible.
    start_date = start_date or DEFAULT_START_DATE

    payments = []
    for _ in range(n):
        amount_rupees = round(random.uniform(150, 25000), 2)
        amount_paise = int(round(amount_rupees * 100))
        created_at_dt = start_date + timedelta(
            days=random.randint(0, 29),
            hours=random.randint(0, 23),
            minutes=random.randint(0, 59),
        )
        status = random.choice(STATUSES)
        captured = status in ("captured", "refunded")
        error_code, error_description = (None, None)
        if status == "failed":
            error_code, error_description = random.choice(FAILURE_REASONS)

        vendor = fake.company()
        method = random.choice(METHODS)
        # Fee + GST per the merchant's contracted rate card; failed payments cost nothing.
        fee_paise, tax_paise = expected_fee(method, amount_paise) if captured else (0, 0)

        payments.append({
            "id": _random_id("pay_"),
            "entity": "payment",
            "amount": amount_paise,
            "currency": "INR",
            "status": status,
            "order_id": _random_id("order_"),
            "invoice_id": None,
            "international": False,
            "method": method,
            "amount_refunded": amount_paise if status == "refunded" else 0,
            "refund_status": "full" if status == "refunded" else None,
            "captured": captured,
            "description": f"Payment for {vendor}",
            **_method_specific_fields(method, fake),
            "email": fake.company_email(),
            "contact": fake.phone_number(),
            "notes": {},
            "fee": fee_paise,
            "tax": tax_paise,
            "error_code": error_code,
            "error_description": error_description,
            "created_at": int(created_at_dt.timestamp()),
        })

    return payments
