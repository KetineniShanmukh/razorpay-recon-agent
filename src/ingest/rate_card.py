"""The merchant's contracted gateway pricing ("rate card").

A merchant agrees a fee percentage per payment method with the gateway,
plus 18% GST on that fee. The gateway's own `fee` / `tax` on each payment
is what it *actually* charged; comparing that against this rate card is how
a finance team catches overcharges.

These rates are synthetic - a plausible negotiated plan, not Razorpay's
published pricing.
"""

RATE_CARD_PCT = {
    "card": 2.0,
    "netbanking": 1.9,
    "wallet": 1.9,
    "upi": 1.5,
}
GST_ON_FEE = 0.18


def expected_fee(method: str, amount_paise: int) -> tuple[int, int]:
    """Return (fee, tax) in paise that the rate card allows for one payment."""
    fee = int(round(amount_paise * RATE_CARD_PCT[method] / 100))
    tax = int(round(fee * GST_ON_FEE))
    return fee, tax
