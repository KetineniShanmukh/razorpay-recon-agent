"""Hop B: payments <-> settlements.

Did every captured payment actually get paid out, and was everything
deducted from the payouts legitimate?

This hop is all rules, no LLM, by design. Razorpay's settlement recon
report states outright which settlement each payment, refund and
adjustment went into, so nothing here needs judgment. It is verification
and arithmetic, which code does exactly and an LLM does not.

Every finding is one of two kinds:
- a **break**: something a finance team must chase (overcharged fee,
  payment never paid out, chargeback, payout that doesn't add up), or
- an **expected** item: legitimate, but it still needs recording (a refund
  deducted from a payout, a recent payment waiting for its payout).
"""

from datetime import date, datetime, timezone

from src.ingest.rate_card import expected_fee

BREAK_TYPES = (
    "fee_overcharge",
    "fee_undercharge",
    "unsettled_payment",
    "unsettled_refund",
    "chargeback",
    "settlement_total_mismatch",
    "unknown_recon_item",
)
EXPECTED_TYPES = ("refund_deduction", "awaiting_payout")


def _day(ts: int) -> date:
    return datetime.fromtimestamp(ts, tz=timezone.utc).date()


def _rs(paise: int) -> str:
    return f"Rs.{paise / 100:,.2f}"


def _finding(type_: str, entity_id: str, payment_id: str | None, settlement_id: str | None,
             amount_paise: int, explanation: str) -> dict:
    return {
        "hop": "B",
        "type": type_,
        "severity": "break" if type_ in BREAK_TYPES else "expected",
        "entity_id": entity_id,
        "payment_id": payment_id,
        "settlement_id": settlement_id,
        "amount_paise": amount_paise,
        "explanation": explanation,
    }


def reconcile_hop_b(payments: list[dict], refunds: list[dict], settlements: list[dict],
                    recon: list[dict]) -> dict:
    """Check payments and refunds against the settlement recon report.

    Returns {"findings": [...], "stats": {...}}. Each finding has hop, type,
    severity ("break" / "expected"), entity_id, payment_id, settlement_id,
    amount_paise (the money at stake) and a plain-English explanation.
    """
    findings: list[dict] = []
    payments_by_id = {p["id"]: p for p in payments}
    recon_by_entity = {r["entity_id"]: r for r in recon}
    lines_by_settlement: dict[str, list[dict]] = {}
    for r in recon:
        lines_by_settlement.setdefault(r["settlement_id"], []).append(r)

    # Payouts so far cover items up to this day. Anything later that isn't
    # in a payout yet is simply waiting for the next one, not a break.
    last_covered = max((_day(r["created_at"]) for r in recon), default=None)

    def _not_yet_due(created_at: int) -> bool:
        return last_covered is None or _day(created_at) > last_covered

    # 1. Every captured payment must be charged per the rate card and appear
    #    in a payout.
    for p in payments:
        if not p["captured"]:
            continue
        line = recon_by_entity.get(p["id"])

        # The gateway fixes its fee at capture (the Payment entity's fee/tax),
        # so an overcharge can be caught before the payment is ever paid out.
        allowed_fee, allowed_tax = expected_fee(p["method"], p["amount"])
        charged = p["fee"] + p["tax"]
        allowed = allowed_fee + allowed_tax
        if charged != allowed:
            type_ = "fee_overcharge" if charged > allowed else "fee_undercharge"
            findings.append(_finding(
                type_, p["id"], p["id"], line["settlement_id"] if line else None, charged - allowed,
                f"{p['method']} payment of {_rs(p['amount'])}: fee + GST charged was {_rs(charged)}, "
                f"but the rate card allows {_rs(allowed)} - "
                f"{'over' if charged > allowed else 'under'}charged by {_rs(abs(charged - allowed))}.",
            ))
        if line is not None and line["fee"] + line["tax"] != charged:
            findings.append(_finding(
                "settlement_total_mismatch", p["id"], p["id"], line["settlement_id"],
                line["fee"] + line["tax"] - charged,
                f"Payout {line['settlement_id']} deducted {_rs(line['fee'] + line['tax'])} in fees for "
                f"{p['id']}, but the payment record says {_rs(charged)} was charged.",
            ))

        if line is None:
            captured_on = _day(p["created_at"]).isoformat()
            if _not_yet_due(p["created_at"]):
                findings.append(_finding(
                    "awaiting_payout", p["id"], p["id"], None, p["amount"],
                    f"Captured on {captured_on}, after the latest day any payout covers "
                    f"({last_covered}) - expected in an upcoming payout.",
                ))
            else:
                findings.append(_finding(
                    "unsettled_payment", p["id"], p["id"], None, p["amount"],
                    f"{_rs(p['amount'])} captured on {captured_on}, but it is in none of the payouts, "
                    f"even though payouts already cover items up to {last_covered}. Likely on hold - "
                    f"raise with the gateway.",
                ))

    # 2. Every refund must be deducted from a payout.
    for r in refunds:
        line = recon_by_entity.get(r["id"])
        if line is not None:
            findings.append(_finding(
                "refund_deduction", r["id"], r["payment_id"], line["settlement_id"], r["amount"],
                f"Refund of {_rs(r['amount'])} for {r['payment_id']} was deducted from payout "
                f"{line['settlement_id']} - make sure the books record this refund.",
            ))
        elif _not_yet_due(r["created_at"]):
            findings.append(_finding(
                "awaiting_payout", r["id"], r["payment_id"], None, r["amount"],
                f"Refund of {_rs(r['amount'])} issued after the latest day any payout covers "
                f"({last_covered}) - expected to be deducted from an upcoming payout.",
            ))
        else:
            findings.append(_finding(
                "unsettled_refund", r["id"], r["payment_id"], None, r["amount"],
                f"Refund of {_rs(r['amount'])} for {r['payment_id']} was issued but never deducted "
                f"from any payout - the gateway may deduct it later or it may be missing.",
            ))

    # 3. Recon lines that aren't plain payments or refunds.
    refund_ids = {r["id"] for r in refunds}
    for line in recon:
        if line["type"] == "adjustment":
            findings.append(_finding(
                "chargeback", line["entity_id"], line["payment_id"], line["settlement_id"], line["debit"],
                f"{_rs(line['debit'])} clawed back from payout {line['settlement_id']} "
                f"({line['description']}). Money lost unless the dispute is contested.",
            ))
        elif (line["type"] == "payment" and line["entity_id"] not in payments_by_id) or (
            line["type"] == "refund" and line["entity_id"] not in refund_ids
        ) or line["type"] not in ("payment", "refund", "adjustment"):
            findings.append(_finding(
                "unknown_recon_item", line["entity_id"], line.get("payment_id"), line["settlement_id"],
                line["credit"] - line["debit"],
                f"Payout {line['settlement_id']} contains {line['type']} {line['entity_id']}, "
                f"which doesn't appear in our own gateway records.",
            ))

    # 4. Each payout must equal its own lines, net of fees and GST.
    for s in settlements:
        lines = lines_by_settlement.get(s["id"], [])
        expected_amount = sum(r["credit"] - r["debit"] - r["fee"] - r["tax"] for r in lines)
        if s["amount"] != expected_amount:
            findings.append(_finding(
                "settlement_total_mismatch", s["id"], None, s["id"], s["amount"] - expected_amount,
                f"Payout {s['id']} paid {_rs(s['amount'])}, but its {len(lines)} recon line(s) add up to "
                f"{_rs(expected_amount)} - off by {_rs(s['amount'] - expected_amount)}.",
            ))

    stats = {t: sum(1 for f in findings if f["type"] == t) for t in BREAK_TYPES + EXPECTED_TYPES}
    stats["breaks"] = sum(1 for f in findings if f["severity"] == "break")
    stats["money_at_stake_paise"] = sum(abs(f["amount_paise"]) for f in findings if f["severity"] == "break")
    return {"findings": findings, "stats": stats}
