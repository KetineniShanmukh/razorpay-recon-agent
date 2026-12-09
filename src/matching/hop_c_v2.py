"""Hop C rules v2: the strongest rule baseline, written on the dev format only.

v1 (hop_c.py) is frozen as the M3 baseline. v2 is the honest stronger
comparison for the agent: v1 plus the obvious extensions M4's classifier
revealed. It is written and frozen before any held-out bank format exists
(see docs/THREE_WAY_PLAN.md, "Revised evaluation design"), and never tuned
afterwards.

v2 = v1 run on a cleaned statement, then two extra stages on what's left:

0. drop_returned:  a credit the bank later returned ("RETURN" debit naming
                   its UTR, same amount) never really arrived. It is removed
                   before v1 runs, so v1 can't match a payout to it.
5. late_exact:     gateway credit with the exact amount of exactly one open
                   payout 0-10 days earlier, unique on both sides. Catches
                   re-credits of returned payouts, which come without a UTR
                   and often outside v1's 3-day window.
6. net_of_charge:  gateway credit short of exactly one open payout, or one
                   2-3 payout combination, by a bank charge (Rs.50 or less),
                   unique on both sides. Lower confidence: the amount is not
                   exact.

Like v1 these rules never guess: two candidates means no match.
"""

import re
from datetime import date, timedelta
from itertools import combinations

from src.matching.hop_c import (
    SUBSET_MAX_CANDIDATES, SUBSET_MAX_SIZE, SUBSET_WINDOW_DAYS,
    _is_gateway_credit, _paise, _settled_on, reconcile_hop_c,
)

LATE_EXACT_WINDOW_DAYS = 10
NET_OF_CHARGE_WINDOW_DAYS = 3
MAX_CHARGE_PAISE = 5_000
STAGES = ("utr_exact", "utr_partial", "amount_date", "subset_sum", "late_exact", "net_of_charge")

_UTR_LIKE = re.compile(r"\d{5,}")


def returned_credit_ids(bank_statement: list[dict]) -> set[str]:
    """Credits the bank later reversed: a RETURN debit naming the credit's digits, same amount."""
    returned = set()
    for debit in bank_statement:
        if debit["debit"] <= 0 or "RETURN" not in debit["narration"].upper():
            continue
        digits = set(_UTR_LIKE.findall(debit["narration"]))
        for c in bank_statement:
            if (c["credit"] == debit["debit"] and c["txn_date"] <= debit["txn_date"]
                    and c["txn_id"] not in returned and digits & set(_UTR_LIKE.findall(c["narration"]))):
                returned.add(c["txn_id"])
                break
    return returned


def reconcile_hop_c_v2(settlements: list[dict], bank_statement: list[dict]) -> dict:
    """Same output shape as reconcile_hop_c, so the same evaluator scores both."""
    returned = returned_credit_ids(bank_statement)
    out = reconcile_hop_c(settlements, [r for r in bank_statement if r["txn_id"] not in returned])

    by_id = {s["id"]: s for s in settlements}
    open_ids = set(out["unmatched_settlement_ids"])
    ambiguous_txns = {a["txn_id"] for a in out["ambiguous"]}
    matched_txns = {m["txn_id"] for m in out["matches"]}
    open_rows = [r for r in bank_statement
                 if _is_gateway_credit(r) and r["txn_id"] not in returned
                 and r["txn_id"] not in matched_txns and r["txn_id"] not in ambiguous_txns]

    def _days(row: dict, sid: str) -> int:
        return (date.fromisoformat(row["txn_date"]) - _settled_on(by_id[sid])).days

    def _apply(proposals: dict[str, list[str]], stage: str, confidence: float, why) -> None:
        """Accept a credit's proposal only if no other credit proposes any of the same payouts."""
        claims: dict[str, int] = {}
        for sids in proposals.values():
            for sid in sids:
                claims[sid] = claims.get(sid, 0) + 1
        for txn_id, sids in proposals.items():
            if any(claims[sid] > 1 for sid in sids):
                continue
            row = next(r for r in open_rows if r["txn_id"] == txn_id)
            sids = sorted(sids, key=lambda i: _settled_on(by_id[i]))
            out["matches"].append({
                "txn_id": txn_id, "settlement_ids": sids, "stage": stage, "confidence": confidence,
                "reason": why(row, sids), "days_late": max(_days(row, sid) for sid in sids),
            })
            open_ids.difference_update(sids)
            open_rows.remove(row)

    # Stage 5: exact amount, wider window.
    proposals = {}
    for row in open_rows:
        hits = [sid for sid in open_ids if by_id[sid]["amount"] == _paise(row["credit"])
                and 0 <= _days(row, sid) <= LATE_EXACT_WINDOW_DAYS]
        if len(hits) == 1:
            proposals[row["txn_id"]] = hits
    _apply(proposals, "late_exact", 0.8, lambda row, sids: (
        f"No usable UTR; the only open payout with exactly this amount in the {LATE_EXACT_WINDOW_DAYS} days "
        f"before the credit, and no other credit competes for it."))

    # Stage 6: short by a bank charge, single payout or bulk combination.
    proposals = {}
    for row in open_rows:
        credit = _paise(row["credit"])
        pool = sorted((sid for sid in open_ids if 0 <= _days(row, sid) <= SUBSET_WINDOW_DAYS),
                      key=lambda i: _settled_on(by_id[i]), reverse=True)[:SUBSET_MAX_CANDIDATES]
        fits = [[sid] for sid in pool if _days(row, sid) <= NET_OF_CHARGE_WINDOW_DAYS
                and 0 < by_id[sid]["amount"] - credit <= MAX_CHARGE_PAISE]
        fits += [list(c) for size in range(2, SUBSET_MAX_SIZE + 1) for c in combinations(pool, size)
                 if 0 < sum(by_id[sid]["amount"] for sid in c) - credit <= MAX_CHARGE_PAISE]
        if len(fits) == 1:
            proposals[row["txn_id"]] = fits[0]
    _apply(proposals, "net_of_charge", 0.7, lambda row, sids: (
        f"Credit is Rs.{(sum(by_id[s]['amount'] for s in sids) - _paise(row['credit'])) / 100:,.2f} short of "
        f"{'payout' if len(sids) == 1 else f'{len(sids)} payouts combined'} - consistent with a bank charge "
        f"deducted at source - and it is the only such fit."))

    matched_txns = {m["txn_id"] for m in out["matches"]}
    out["unmatched_settlement_ids"] = sorted(open_ids)
    out["unmatched_bank_txn_ids"] = [r["txn_id"] for r in bank_statement if r["txn_id"] not in matched_txns]
    out["returned_credit_ids"] = sorted(returned)
    out["stats"].update({
        "settlements_matched": sum(len(m["settlement_ids"]) for m in out["matches"]),
        "by_stage": {st: sum(1 for m in out["matches"] if m["stage"] == st) for st in STAGES},
        "returned_credits": len(returned),
        "late_credits": sum(1 for m in out["matches"] if m["days_late"] > 1),
    })
    return out
