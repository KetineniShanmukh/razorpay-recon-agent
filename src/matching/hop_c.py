"""Hop C: settlements <-> bank statement.

Did each payout the gateway says it made actually land in the bank?

Unlike hop B, nothing here links the two sides for us. The bank statement
is free-text narrations and amounts in rupees, so matching is real work.
Rules run from most certain to least, each stage seeing only what the
earlier ones left:

1. utr_exact:    the full 12-digit UTR appears in the narration and the
                 amount is exact. A UTR is unique, so a late credit still
                 matches; the delay is recorded, not held against it.
2. utr_partial:  the narration holds only part of a UTR (banks truncate
                 narrations). Its digits must begin exactly one remaining
                 settlement's UTR, and the amount must be exact.
3. amount_date:  no usable UTR. The narration names the gateway, and
                 exactly one remaining settlement has the exact amount
                 within a few days before the credit. The credit must also be
                 the only one claiming that settlement.
4. subset_sum:   a bulk credit equal to the exact sum of 2-3 nearby payouts.
                 Exactly one such combination means a match. More than one
                 is recorded as ambiguous, with the candidates, for the
                 agent (stage 3) to investigate.

The arithmetic in stage 4 is deliberately code, not an LLM: finding which
payouts sum to a credit is exact search, which code gets right every time.

Anything still unmatched is reported as unmatched. These rules never guess.
"""

import re
from datetime import date, datetime, timedelta, timezone
from itertools import combinations

GATEWAY_KEYWORD = "RAZORPAY"
FULL_UTR_LEN = 12
MIN_PARTIAL_UTR_LEN = 5
AMOUNT_DATE_WINDOW_DAYS = 3   # credit expected on the payout day, allow a little slack
SUBSET_WINDOW_DAYS = 5        # payouts considered for one bulk credit
SUBSET_MAX_SIZE = 3
SUBSET_MAX_CANDIDATES = 12    # bounds the search: C(12,3) = 220 combinations at most

_DIGIT_RUN = re.compile(r"\d+")


def _settled_on(s: dict) -> date:
    return datetime.fromtimestamp(s["created_at"], tz=timezone.utc).date()


def _paise(rupees: float) -> int:
    return int(round(rupees * 100))


def _digit_runs(narration: str) -> list[str]:
    return [d for d in _DIGIT_RUN.findall(narration) if len(d) >= MIN_PARTIAL_UTR_LEN]


def _is_gateway_credit(row: dict) -> bool:
    return row["credit"] > 0 and GATEWAY_KEYWORD in row["narration"].upper()


def reconcile_hop_c(settlements: list[dict], bank_statement: list[dict]) -> dict:
    """Match payouts to bank credits.

    Returns:
        {
          "matches": [{"txn_id", "settlement_ids", "stage", "confidence", "reason", "days_late"}],
          "ambiguous": [{"txn_id", "candidates": [[settlement ids], ...], "reason"}],
          "unmatched_settlement_ids": [...],   # payouts with no bank credit found
          "unmatched_bank_txn_ids": [...],     # bank rows not explained by a payout
          "stats": {...},
        }
    """
    open_settlements = {s["id"]: s for s in settlements}
    open_rows = {r["txn_id"]: r for r in bank_statement if r["credit"] > 0}
    rows_by_id = {r["txn_id"]: r for r in bank_statement}
    matches: list[dict] = []
    ambiguous: dict[str, dict] = {}

    def _claim(txn_id: str, settlement_ids: list[str], stage: str, confidence: float, reason: str) -> None:
        credited_on = date.fromisoformat(rows_by_id[txn_id]["txn_date"])
        latest_payout = max(_settled_on(open_settlements[sid]) for sid in settlement_ids)
        matches.append({
            "txn_id": txn_id,
            "settlement_ids": settlement_ids,
            "stage": stage,
            "confidence": confidence,
            "reason": reason,
            "days_late": (credited_on - latest_payout).days,
        })
        for sid in settlement_ids:
            del open_settlements[sid]
        del open_rows[txn_id]
        ambiguous.pop(txn_id, None)

    # Stage 1: full UTR + exact amount.
    utr_index = {s["utr"]: s for s in open_settlements.values()}
    for txn_id, row in list(open_rows.items()):
        for run in _digit_runs(row["narration"]):
            s = utr_index.get(run) if len(run) == FULL_UTR_LEN else None
            if s and s["id"] in open_settlements and s["amount"] == _paise(row["credit"]):
                _claim(txn_id, [s["id"]], "utr_exact", 1.0,
                       f"Full UTR {run} in the narration and the amount matches to the paisa.")
                break

    # Stage 2: partial UTR (a prefix of exactly one open payout's UTR) + exact amount.
    for txn_id, row in list(open_rows.items()):
        for run in _digit_runs(row["narration"]):
            if len(run) >= FULL_UTR_LEN:
                continue
            hits = [s for s in open_settlements.values() if s["utr"].startswith(run)]
            if len(hits) == 1 and hits[0]["amount"] == _paise(row["credit"]):
                _claim(txn_id, [hits[0]["id"]], "utr_partial", 0.95,
                       f"Narration holds a truncated UTR ({run}) that begins exactly one payout's UTR, "
                       f"and the amount matches to the paisa.")
                break

    def _window(credited_on: date, days: int) -> list[dict]:
        return [s for s in open_settlements.values()
                if timedelta(0) <= credited_on - _settled_on(s) <= timedelta(days=days)]

    # Stage 3: exact amount within the date window, unique on both sides.
    proposals: dict[str, str] = {}
    for txn_id, row in open_rows.items():
        if not _is_gateway_credit(row):
            continue
        credited_on = date.fromisoformat(row["txn_date"])
        hits = [s for s in _window(credited_on, AMOUNT_DATE_WINDOW_DAYS) if s["amount"] == _paise(row["credit"])]
        if len(hits) == 1:
            proposals[txn_id] = hits[0]["id"]
        elif len(hits) > 1:
            ambiguous[txn_id] = {
                "txn_id": txn_id,
                "candidates": [[s["id"]] for s in hits],
                "reason": f"{len(hits)} payouts have exactly this amount within {AMOUNT_DATE_WINDOW_DAYS} days.",
            }
    claimed_by: dict[str, list[str]] = {}
    for txn_id, sid in proposals.items():
        claimed_by.setdefault(sid, []).append(txn_id)
    for sid, txn_ids in claimed_by.items():
        if len(txn_ids) == 1:
            _claim(txn_ids[0], [sid], "amount_date", 0.85,
                   "No usable UTR; this is the only payout with exactly this amount in the days before "
                   "the credit, and no other credit competes for it.")
        else:
            for txn_id in txn_ids:
                ambiguous[txn_id] = {
                    "txn_id": txn_id,
                    "candidates": [[sid]],
                    "reason": f"{len(txn_ids)} credits of the same amount compete for one payout.",
                }

    # Stage 4: bounded subset-sum for bulk credits.
    for txn_id, row in sorted(open_rows.items(), key=lambda kv: kv[1]["txn_date"]):
        if not _is_gateway_credit(row) or txn_id in ambiguous:
            continue
        credited_on = date.fromisoformat(row["txn_date"])
        target = _paise(row["credit"])
        pool = sorted(_window(credited_on, SUBSET_WINDOW_DAYS), key=_settled_on, reverse=True)
        pool = pool[:SUBSET_MAX_CANDIDATES]
        fits = [
            [s["id"] for s in combo]
            for size in range(2, SUBSET_MAX_SIZE + 1)
            for combo in combinations(pool, size)
            if sum(s["amount"] for s in combo) == target
        ]
        if len(fits) == 1:
            _claim(txn_id, sorted(fits[0], key=lambda sid: _settled_on(open_settlements[sid])), "subset_sum", 0.9,
                   f"Bulk credit equals the exact sum of {len(fits[0])} payouts from the preceding "
                   f"{SUBSET_WINDOW_DAYS} days, and no other combination fits.")
        elif len(fits) > 1:
            ambiguous[txn_id] = {
                "txn_id": txn_id,
                "candidates": fits,
                "reason": f"{len(fits)} different combinations of payouts sum exactly to this credit.",
            }

    matched_txn_ids = {m["txn_id"] for m in matches}
    unmatched_bank = [r["txn_id"] for r in bank_statement if r["txn_id"] not in matched_txn_ids]
    stats = {
        "settlements": len(settlements),
        "settlements_matched": sum(len(m["settlement_ids"]) for m in matches),
        "by_stage": {st: sum(1 for m in matches if m["stage"] == st)
                     for st in ("utr_exact", "utr_partial", "amount_date", "subset_sum")},
        "ambiguous": len(ambiguous),
        "late_credits": sum(1 for m in matches if m["days_late"] > 1),
    }
    return {
        "matches": matches,
        "ambiguous": list(ambiguous.values()),
        "unmatched_settlement_ids": sorted(open_settlements),
        "unmatched_bank_txn_ids": unmatched_bank,
        "stats": stats,
    }
