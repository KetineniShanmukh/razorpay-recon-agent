"""Builds the money trail after the gateway: refunds, chargebacks,
settlements, the settlement recon report, and the merchant's bank statement.

    payments --(hop B)--> settlements --(hop C)--> bank statement

Each output mirrors a real-world shape:
- refunds: Razorpay's Refund entity.
- settlements: Razorpay's Settlement entity. One payout per day, T+2, net of
  fees, GST, refunds and chargebacks.
- settlement_recon: Razorpay's settlement recon report. One row per settled
  item (payment / refund / adjustment) naming the settlement it went into.
- bank_statement: a typical Indian current-account export. Amounts are in
  rupees, with free-text narrations.

Breaks are injected at both hops and written to a ground-truth answer key.
Like the ledger's answer key, it must never be fed to the matching engine;
it exists only to score it.

Hop B (payments <-> settlements):
- fee_overcharge: the gateway charged more than the rate card allows.
- unsettled_payment: a captured payment was put on hold and never paid out.
- chargeback: an adjustment clawed a payment back out of a later payout.
(Refunds are deducted too, but they are expected deductions, not breaks.)

Hop C (settlements <-> bank), one noise type per settlement:
- clean: credit with the full UTR in the narration, exact amount, on time.
- utr_missing / utr_truncated: the narration has no UTR, or only part of it.
- clubbed_credit: the bank combined 2-3 consecutive payouts into one credit.
- delayed_credit: the credit landed 4-8 days late.
- missing_credit: the payout never reached the bank.
- bank_charge: the credit is fine, but the bank posted a separate charge
  debit with no UTR, which has to be linked back to the right credit.
Harder, added once exact-match rules scored 100% on the types above:
- clubbed_net_of_charge: a bulk credit with a bank charge deducted at
  source, so no combination of payouts sums to it exactly.
- credit_net_of_charge: a single payout, no UTR, a few rupees short.
- reversed_recredit: credited with its full UTR, returned by the bank the
  next day ("NEFT RETURN"), then re-credited days later without a UTR. The
  re-credit is the real one; the first credit is a trap for UTR matching.
Plus unrelated credits (interest, direct customer transfers) with no
settlement behind them. These must never be force-matched.
"""

import random
import string
from datetime import date, datetime, timedelta, timezone

from src.ingest.rate_card import GST_ON_FEE, expected_fee

SETTLEMENT_LAG_DAYS = 2
CLUB_MAX_GAP_DAYS = 2  # bulk credits only combine payouts this close together
OVERCHARGE_RATE = 0.05
HOLD_RATE = 0.03
CHARGEBACK_RATE = 0.03

# FROZEN 2026-10-18, before any agent code: the agent is scored on exactly
# this mix. tests/test_benchmark_freeze.py fails if it changes; any change
# must be deliberate, dated in PROGRESS.md, and re-measured for every system.
BANK_NOISE_WEIGHTS = {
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
CLUBBED_TYPES = ("clubbed_credit", "clubbed_net_of_charge")

OPENING_BALANCE = 250_000.00  # rupees
GATEWAY_NARRATION = "NEFT CR-RAZORPAY SOFTWARE PVT LTD"
BANK_CHARGE_AMOUNTS = [5.90, 11.80, 17.70, 23.60]  # small NEFT charges incl. GST, in rupees
UNRELATED_PAYERS = ["ACME TRADERS", "SHREE BALAJI ENTERPRISES", "NORTHWIND SUPPLIES", "KAVERI EXPORTS"]


def _random_id(rng: random.Random, prefix: str, length: int = 14) -> str:
    return prefix + "".join(rng.choices(string.ascii_letters + string.digits, k=length))


def _day(ts: int) -> date:
    return datetime.fromtimestamp(ts, tz=timezone.utc).date()


def _ts(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


def _inject_hop_b_breaks(payments: list[dict], rng: random.Random) -> dict:
    """Pick payments for fee overcharges, holds and chargebacks. The three
    sets don't overlap, so each payment has at most one hop-B break and the
    answer key stays unambiguous. Mutates payment fees in place for
    overcharges, because the gateway's `fee` field is what it actually charged."""
    captured = [p for p in payments if p["captured"]]
    clean_captured = [p for p in captured if p["status"] == "captured"]  # not refunded

    def _count(rate: float, pool: list) -> int:
        return min(len(pool), max(1, round(len(captured) * rate)))

    overcharged = rng.sample(clean_captured, _count(OVERCHARGE_RATE, clean_captured))
    pool = [p for p in clean_captured if p not in overcharged]
    on_hold = rng.sample(pool, _count(HOLD_RATE, pool))
    pool = [p for p in pool if p not in on_hold]
    charged_back = rng.sample(pool, _count(CHARGEBACK_RATE, pool))

    fee_overcharges = []
    for p in overcharged:
        allowed_fee, allowed_tax = expected_fee(p["method"], p["amount"])
        p["fee"] = int(round(allowed_fee * rng.uniform(1.25, 1.6)))
        p["tax"] = int(round(p["fee"] * GST_ON_FEE))
        fee_overcharges.append({
            "payment_id": p["id"],
            "charged_fee": p["fee"], "charged_tax": p["tax"],
            "expected_fee": allowed_fee, "expected_tax": allowed_tax,
        })

    return {
        "fee_overcharges": fee_overcharges,
        "on_hold_ids": {p["id"] for p in on_hold},
        "charged_back": charged_back,
    }


def _build_refunds(payments: list[dict], rng: random.Random) -> list[dict]:
    refunds = []
    for p in payments:
        if p["amount_refunded"]:
            created = p["created_at"] + rng.randint(1, 10) * 86400 + rng.randint(0, 86399)
            refunds.append({
                "id": _random_id(rng, "rfnd_"),
                "entity": "refund",
                "amount": p["amount_refunded"],
                "currency": "INR",
                "payment_id": p["id"],
                "status": "processed",
                "created_at": created,
            })
    return refunds


def _build_adjustments(charged_back: list[dict], rng: random.Random) -> list[dict]:
    return [{
        "id": _random_id(rng, "adj_"),
        "entity": "adjustment",
        "amount": -p["amount"],
        "currency": "INR",
        "payment_id": p["id"],
        "description": f"Chargeback debit for {p['id']}",
        "created_at": p["created_at"] + rng.randint(5, 15) * 86400 + rng.randint(0, 86399),
    } for p in charged_back]


def _settle(payments, refunds, adjustments, on_hold_ids, rng) -> tuple[list, list, list]:
    """Group every settleable item by the day it happened and pay each day
    out at T+2. Net = payments - fees - GST - refunds - chargebacks.

    A day whose net is zero or negative can't be paid out. Its items roll
    into the next day's payout, the way Razorpay recovers a negative balance
    from the next settlement. Items still in deficit after the last day
    stay pending.

    Returns (settlements, recon_rows, pending_entity_ids)."""
    items = []  # (day, recon row without settlement fields)
    for p in payments:
        if p["captured"] and p["id"] not in on_hold_ids:
            items.append((_day(p["created_at"]), {
                "entity_id": p["id"], "type": "payment", "payment_id": p["id"],
                "credit": p["amount"], "debit": 0, "fee": p["fee"], "tax": p["tax"],
                "description": p["description"], "created_at": p["created_at"],
            }))
    for r in refunds:
        items.append((_day(r["created_at"]), {
            "entity_id": r["id"], "type": "refund", "payment_id": r["payment_id"],
            "credit": 0, "debit": r["amount"], "fee": 0, "tax": 0,
            "description": f"Refund for {r['payment_id']}", "created_at": r["created_at"],
        }))
    for a in adjustments:
        items.append((_day(a["created_at"]), {
            "entity_id": a["id"], "type": "adjustment", "payment_id": a["payment_id"],
            "credit": 0, "debit": -a["amount"], "fee": 0, "tax": 0,
            "description": a["description"], "created_at": a["created_at"],
        }))

    by_day: dict[date, list[dict]] = {}
    for d, row in items:
        by_day.setdefault(d, []).append(row)

    settlements, recon_rows = [], []
    carried: list[dict] = []
    for d in sorted(by_day):
        batch = carried + by_day[d]
        fees = sum(r["fee"] for r in batch)
        tax = sum(r["tax"] for r in batch)
        net = sum(r["credit"] - r["debit"] for r in batch) - fees - tax
        if net <= 0:
            carried = batch
            continue
        carried = []

        settled_at = _ts(d + timedelta(days=SETTLEMENT_LAG_DAYS))
        settlement = {
            "id": _random_id(rng, "setl_"),
            "entity": "settlement",
            "amount": net,
            "status": "processed",
            "fees": fees,
            "tax": tax,
            "utr": "".join(rng.choices(string.digits, k=12)),
            "created_at": settled_at,
        }
        settlements.append(settlement)
        for r in batch:
            recon_rows.append({
                **r,
                "settlement_id": settlement["id"],
                "settlement_utr": settlement["utr"],
                "settled_at": settled_at,
            })

    return settlements, recon_rows, [r["entity_id"] for r in carried]


def _build_bank_statement(settlements: list[dict], rng: random.Random, unrelated_credits: int) -> tuple[list, dict]:
    """Turn payouts into bank rows with hop-C noise. Returns (rows, hop_c_truth)."""
    names = list(BANK_NOISE_WEIGHTS)
    weights = list(BANK_NOISE_WEIGHTS.values())
    rows = []  # internal fields (prefixed _) are stripped before output
    settlement_truth = []

    i = 0
    while i < len(settlements):
        s = settlements[i]
        noise = rng.choices(names, weights=weights, k=1)[0]

        if noise in CLUBBED_TYPES and i + 1 < len(settlements):
            size = 3 if (i + 2 < len(settlements) and rng.random() < 0.3) else 2
            # A bank batches payouts arriving on the same or adjacent days,
            # not ones a week apart that happen to be neighbours in the list.
            group = [g for g in settlements[i:i + size]
                     if (_day(g["created_at"]) - _day(s["created_at"])).days <= CLUB_MAX_GAP_DAYS]
        if noise in CLUBBED_TYPES and i + 1 < len(settlements) and len(group) >= 2:
            charge = rng.choice(BANK_CHARGE_AMOUNTS) if noise == "clubbed_net_of_charge" else 0.0
            row = {
                "_date": _day(group[-1]["created_at"]),
                "narration": f"{GATEWAY_NARRATION}-BULK STLMT",
                "credit": round(sum(g["amount"] for g in group) / 100 - charge, 2), "debit": 0.0,
                "_kind": "settlement_credit", "_settlement_ids": [g["id"] for g in group],
                "_charge": charge,
            }
            rows.append(row)
            settlement_truth += [{"settlement_id": g["id"], "_row": row, "noise": noise} for g in group]
            i += len(group)
            continue
        if noise == "clubbed_credit":
            noise = "clean"  # nothing left to club with
        elif noise == "clubbed_net_of_charge":
            noise = "credit_net_of_charge"

        i += 1
        if noise == "missing_credit":
            settlement_truth.append({"settlement_id": s["id"], "_row": None, "noise": noise})
            continue

        credit_date = _day(s["created_at"])
        narration = f"{GATEWAY_NARRATION}-{s['utr']}"
        charge = 0.0
        if noise in ("utr_missing", "credit_net_of_charge"):
            narration = GATEWAY_NARRATION
        elif noise == "utr_truncated":
            narration = f"{GATEWAY_NARRATION}-{s['utr'][:rng.randint(5, 8)]}"
        elif noise == "delayed_credit":
            credit_date += timedelta(days=rng.randint(4, 8))
        if noise == "credit_net_of_charge":
            charge = rng.choice(BANK_CHARGE_AMOUNTS)

        if noise == "reversed_recredit":
            # First attempt lands with the full UTR, then bounces back.
            bounced = {
                "_date": credit_date, "narration": narration,
                "credit": round(s["amount"] / 100, 2), "debit": 0.0,
                "_kind": "reversed_credit", "_settlement_ids": [s["id"]],
            }
            rows.append(bounced)
            rows.append({
                "_date": credit_date + timedelta(days=1), "narration": f"NEFT RETURN-{s['utr']}-ACCT VALIDATION FAILED",
                "credit": 0.0, "debit": round(s["amount"] / 100, 2),
                "_kind": "reversal_debit", "_settlement_ids": [s["id"]], "_linked_row": bounced,
            })
            credit_date += timedelta(days=1 + rng.randint(2, 4))
            narration = GATEWAY_NARRATION

        row = {
            "_date": credit_date, "narration": narration,
            "credit": round(s["amount"] / 100 - charge, 2), "debit": 0.0,
            "_kind": "settlement_credit", "_settlement_ids": [s["id"]], "_charge": charge,
        }
        rows.append(row)
        settlement_truth.append({"settlement_id": s["id"], "_row": row, "noise": noise})

        if noise == "bank_charge":
            rows.append({
                "_date": credit_date, "narration": "NEFT INWARD CHGS INCL GST",
                "credit": 0.0, "debit": rng.choice(BANK_CHARGE_AMOUNTS),
                "_kind": "bank_charge", "_settlement_ids": [], "_linked_row": row,
            })

    if settlements:
        first, last = _day(settlements[0]["created_at"]), _day(settlements[-1]["created_at"])
        span = max((last - first).days, 1)
        for _ in range(unrelated_credits):
            d = first + timedelta(days=rng.randint(0, span))
            if rng.random() < 0.3:
                narration, amount = f"INT.PD {d.strftime('%d-%m-%Y')}", round(rng.uniform(50, 900), 2)
            else:
                payer = rng.choice(UNRELATED_PAYERS)
                narration = f"NEFT CR-{payer}-INV{rng.randint(1000, 9999)}"
                amount = round(rng.uniform(2_000, 60_000), 2)
            rows.append({
                "_date": d, "narration": narration, "credit": amount, "debit": 0.0,
                "_kind": "unrelated_credit", "_settlement_ids": [],
            })

    rows.sort(key=lambda r: r["_date"])  # stable: keeps a charge right after its credit
    balance = OPENING_BALANCE
    for n, row in enumerate(rows, start=1):
        row["txn_id"] = f"BNK{n:05d}"
        balance = round(balance + row["credit"] - row["debit"], 2)
        row["balance"] = balance

    hop_c_truth = {
        "settlements": [{
            "settlement_id": t["settlement_id"],
            "bank_txn_id": t["_row"]["txn_id"] if t["_row"] else None,
            "noise": t["noise"],
        } for t in settlement_truth],
        "bank_rows": [{
            "txn_id": r["txn_id"],
            "kind": r["_kind"],
            "settlement_ids": r["_settlement_ids"],
            "linked_txn_id": r["_linked_row"]["txn_id"] if "_linked_row" in r else None,
            # Bank charge deducted at source from this credit, in paise (0 if none).
            "deducted_charge_paise": int(round(r.get("_charge", 0.0) * 100)),
        } for r in rows],
    }
    statement = [{
        "txn_id": r["txn_id"],
        "txn_date": r["_date"].isoformat(),
        "value_date": r["_date"].isoformat(),
        "narration": r["narration"],
        "credit": r["credit"],
        "debit": r["debit"],
        "balance": r["balance"],
    } for r in rows]
    return statement, hop_c_truth


def build_settlement_chain(payments: list[dict], seed: int = 42, unrelated_credits: int = 3) -> dict:
    """Build everything downstream of the gateway's payments.

    Returns a dict with:
      payments          - copies of the input, with overcharged fees applied
                          (build the internal ledger from THESE, not the input)
      refunds, adjustments, settlements, settlement_recon, bank_statement
      ground_truth      - {"hop_b": {...}, "hop_c": {...}}, scoring only
    """
    rng = random.Random(seed + 7)  # own stream: doesn't disturb the global generators
    payments = [dict(p) for p in payments]

    hop_b = _inject_hop_b_breaks(payments, rng)
    refunds = _build_refunds(payments, rng)
    adjustments = _build_adjustments(hop_b["charged_back"], rng)
    settlements, recon, pending = _settle(payments, refunds, adjustments, hop_b["on_hold_ids"], rng)
    bank_statement, hop_c_truth = _build_bank_statement(settlements, rng, unrelated_credits)

    ground_truth = {
        "hop_b": {
            "fee_overcharges": hop_b["fee_overcharges"],
            "unsettled_payment_ids": sorted(hop_b["on_hold_ids"]),
            "chargebacks": [
                {"adjustment_id": a["id"], "payment_id": a["payment_id"], "amount": -a["amount"]}
                for a in adjustments
            ],
            "refund_ids": [r["id"] for r in refunds],
            # Not a break: items waiting for a later payout to absorb a deficit.
            "pending_negative_balance_ids": pending,
        },
        "hop_c": hop_c_truth,
    }

    return {
        "payments": payments,
        "refunds": refunds,
        "adjustments": adjustments,
        "settlements": settlements,
        "settlement_recon": recon,
        "bank_statement": bank_statement,
        "ground_truth": ground_truth,
    }
