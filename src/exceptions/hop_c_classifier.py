"""Explains everything the hop C rules left behind.

The hop C rules (src/matching/hop_c.py) only say "matched" or "not matched".
This classifier gives every leftover item a type, a plain-English
explanation and, where it can, candidate records. Those candidates are the
starting point for the agent (stage 3), the same way the hop A classifier's
explanation feeds the existing stage 3 prompt.

It never decides anything: it does not create or undo a match. It labels
and suggests, so it is scored on two things: did it pick the right label, and
does its candidate list contain the true answer?

Payout-level types (one per payout the rules couldn't settle cleanly):
- reversed_credit:            the rules matched this payout to a credit the
                              bank later returned ("NEFT RETURN"); the money
                              is not actually in. Points to a likely re-credit.
- short_credit_candidate:     a gateway credit a few rupees short of this
                              payout arrived around the payout date - a
                              bank charge deducted at source, probably.
- short_bulk_credit_candidate: this payout plus 1-2 neighbours nearly sums to
                              a bulk credit (short by a bank charge).
- ambiguous_candidates:       the rules found several exact fits.
- credit_not_found:           nothing near - the money may never have arrived.

Bank-row-level types (one per bank row no payout explains):
- reversal_debit:             a returned credit, linked to the credit it undid.
- bank_charge_debit:          a bank charge, linked to its credit when clear.
- unidentified_gateway_credit: a gateway credit the rules couldn't place.
- interest_credit / non_gateway_credit: not a payout at all; record it
                              elsewhere, never match it to a payout.
- unidentified_debit:         any other debit.
"""

import re
from datetime import date, datetime, timezone
from itertools import combinations

from src.matching.hop_c import GATEWAY_KEYWORD, SUBSET_MAX_SIZE, SUBSET_WINDOW_DAYS

MAX_CHARGE_PAISE = 5_000        # a bank charge deducted at source is at most Rs.50
SHORT_CREDIT_WINDOW_DAYS = 3    # same window as the rules' amount + date stage
RECREDIT_WINDOW_DAYS = 10       # a returned payout is usually re-sent within days

BREAK_TYPES = (
    "reversed_credit", "short_credit_candidate", "short_bulk_credit_candidate",
    "ambiguous_candidates", "credit_not_found", "unidentified_gateway_credit", "unidentified_debit",
)

_DIGITS = re.compile(r"\d{5,}")


def _paise(rupees: float) -> int:
    return int(round(rupees * 100))


def _rs(paise: int) -> str:
    return f"Rs.{paise / 100:,.2f}"


def _settled_on(s: dict) -> date:
    return datetime.fromtimestamp(s["created_at"], tz=timezone.utc).date()


def _row_date(row: dict) -> date:
    return date.fromisoformat(row["txn_date"])


def _exception(subject: str, id_: str, type_: str, amount_paise: int, explanation: str,
               candidates: list | None = None, related_txn_ids: list | None = None) -> dict:
    return {
        "hop": "C",
        "subject": subject,                # "settlement" or "bank_row"
        "id": id_,
        "type": type_,
        "severity": "break" if type_ in BREAK_TYPES else "expected",
        "amount_paise": amount_paise,
        "candidates": candidates or [],     # lists of settlement ids, best guess first
        "related_txn_ids": related_txn_ids or [],
        "explanation": explanation,
    }


def classify_hop_c(settlements: list[dict], bank_statement: list[dict], hop_c_output: dict) -> list[dict]:
    """Return one exception per payout or bank row the rules left unexplained."""
    settlements_by_id = {s["id"]: s for s in settlements}
    rows = {r["txn_id"]: r for r in bank_statement}
    match_by_txn = {m["txn_id"]: m for m in hop_c_output["matches"]}
    exceptions: list[dict] = []

    # 1. Reversals: a "RETURN" debit naming a credit's UTR, for the same amount.
    reversed_by_settlement: dict[str, str] = {}   # settlement id -> bounced credit txn id
    explained_debits: set[str] = set()
    for debit in bank_statement:
        if not (debit["debit"] > 0 and "RETURN" in debit["narration"].upper()):
            continue
        utrs = set(_DIGITS.findall(debit["narration"]))
        bounced = next((
            c for c in bank_statement
            if c["credit"] == debit["debit"] and _row_date(c) <= _row_date(debit)
            and utrs & set(_DIGITS.findall(c["narration"]))
        ), None)
        if bounced is None:
            continue
        explained_debits.add(debit["txn_id"])
        exceptions.append(_exception(
            "bank_row", debit["txn_id"], "reversal_debit", _paise(debit["debit"]),
            f"The bank returned credit {bounced['txn_id']} ({_rs(_paise(bounced['credit']))}, "
            f"{bounced['txn_date']}) the next day - that money did not stay in the account.",
            related_txn_ids=[bounced["txn_id"]],
        ))
        if bounced["txn_id"] in match_by_txn:
            for sid in match_by_txn[bounced["txn_id"]]["settlement_ids"]:
                reversed_by_settlement[sid] = bounced["txn_id"]

    # Payouts still looking for their money: unmatched, or matched to a bounced credit.
    open_ids = set(hop_c_output["unmatched_settlement_ids"]) | set(reversed_by_settlement)
    explained_txns = (set(match_by_txn) - set(reversed_by_settlement.values())) | explained_debits

    # 2. Gateway credits the rules couldn't place: look for near candidates.
    hint_for_settlement: dict[str, tuple[str, list, str]] = {}   # sid -> (type, candidates, txn_id)
    recredit_for_settlement: dict[str, str] = {}
    for row in bank_statement:
        if row["txn_id"] in explained_txns or row["txn_id"] in reversed_by_settlement.values():
            continue
        if row["credit"] <= 0:
            continue
        amount = _paise(row["credit"])
        if GATEWAY_KEYWORD not in row["narration"].upper():
            interest = row["narration"].upper().startswith("INT.PD")
            exceptions.append(_exception(
                "bank_row", row["txn_id"], "interest_credit" if interest else "non_gateway_credit", amount,
                "Interest credited by the bank - not a payout; record it as interest income."
                if interest else
                "Credit from someone other than the gateway - not a payout. Record it as a direct "
                "receipt and never match it to a payout.",
            ))
            continue

        credited_on = _row_date(row)
        open_payouts = [settlements_by_id[sid] for sid in open_ids]

        recredits = [s for s in open_payouts if s["id"] in reversed_by_settlement and s["amount"] == amount
                     and 0 < (credited_on - _settled_on(s)).days <= RECREDIT_WINDOW_DAYS]
        shorts = [s for s in open_payouts
                  if 0 < s["amount"] - amount <= MAX_CHARGE_PAISE
                  and 0 <= (credited_on - _settled_on(s)).days <= SHORT_CREDIT_WINDOW_DAYS]
        nearby = sorted((s for s in open_payouts if 0 <= (credited_on - _settled_on(s)).days <= SUBSET_WINDOW_DAYS),
                        key=_settled_on)
        bulk = [[s["id"] for s in combo]
                for size in range(2, SUBSET_MAX_SIZE + 1)
                for combo in combinations(nearby, size)
                if 0 < sum(s["amount"] for s in combo) - amount <= MAX_CHARGE_PAISE]

        if recredits:
            candidates, why = [[s["id"]] for s in recredits], (
                f"same amount as payout(s) {', '.join(s['id'] for s in recredits)} whose first credit "
                f"was returned - most likely the re-credit")
            for s in recredits:
                recredit_for_settlement[s["id"]] = row["txn_id"]
        elif shorts or bulk:
            candidates = [[s["id"]] for s in sorted(shorts, key=lambda s: s["amount"] - amount)] + bulk
            for s in shorts:
                hint_for_settlement.setdefault(s["id"], ("short_credit_candidate", [[s["id"]]], row["txn_id"]))
            for combo in bulk:
                for sid in combo:
                    hint_for_settlement.setdefault(sid, ("short_bulk_credit_candidate", [combo], row["txn_id"]))
            gaps = [settlements_by_id[c[0]]["amount"] - amount if len(c) == 1
                    else sum(settlements_by_id[sid]["amount"] for sid in c) - amount for c in candidates]
            why = (f"{len(candidates)} payout candidate(s) sit just above this credit "
                   f"(short by {', '.join(_rs(g) for g in gaps)}) - a bank charge deducted at source, probably")
        else:
            candidates, why = [], "no open payout is equal or close to this amount"
        exceptions.append(_exception(
            "bank_row", row["txn_id"], "unidentified_gateway_credit", amount,
            f"Gateway credit of {_rs(amount)} on {row['txn_date']} that no rule could place: {why}.",
            candidates=candidates,
        ))

    # 3. Every open payout gets a type.
    ambiguous = {sid: a for a in hop_c_output["ambiguous"] for c in a["candidates"] for sid in c}
    for sid in sorted(open_ids, key=lambda i: _settled_on(settlements_by_id[i])):
        s = settlements_by_id[sid]
        if sid in reversed_by_settlement:
            recredit = recredit_for_settlement.get(sid)
            exceptions.append(_exception(
                "settlement", sid, "reversed_credit", s["amount"],
                f"Rules matched payout {sid} ({_rs(s['amount'])}) to credit {reversed_by_settlement[sid]}, "
                f"but the bank returned that credit. "
                + (f"Credit {recredit} for the same amount arrived later without a UTR - likely the re-credit."
                   if recredit else "No re-credit found yet - chase the gateway."),
                related_txn_ids=[reversed_by_settlement[sid]] + ([recredit] if recredit else []),
            ))
        elif sid in ambiguous:
            a = ambiguous[sid]
            exceptions.append(_exception(
                "settlement", sid, "ambiguous_candidates", s["amount"],
                f"Payout {sid} ({_rs(s['amount'])}) could be part of credit {a['txn_id']}, but {a['reason']}",
                candidates=a["candidates"], related_txn_ids=[a["txn_id"]],
            ))
        elif sid in hint_for_settlement:
            type_, candidates, txn_id = hint_for_settlement[sid]
            credit = _paise(rows[txn_id]["credit"])
            total = sum(settlements_by_id[x]["amount"] for x in candidates[0])
            exceptions.append(_exception(
                "settlement", sid, type_, s["amount"],
                (f"No exact credit for payout {sid} ({_rs(s['amount'])}). Credit {txn_id} of {_rs(credit)} "
                 if type_ == "short_credit_candidate" else
                 f"No exact credit for payout {sid}. Together with {', '.join(x for x in candidates[0] if x != sid)} "
                 f"it sums to {_rs(total)}, and bulk credit {txn_id} of {_rs(credit)} ")
                + f"is short by {_rs(total - credit)} - consistent with a bank charge deducted at source.",
                candidates=candidates, related_txn_ids=[txn_id],
            ))
        else:
            exceptions.append(_exception(
                "settlement", sid, "credit_not_found", s["amount"],
                f"Payout {sid} of {_rs(s['amount'])} (settled {_settled_on(s)}, UTR {s['utr']}) has no "
                f"matching or near credit in the statement - the money may never have arrived. "
                f"Raise with the gateway, quoting the UTR.",
            ))

    # 4. Remaining debits: bank charges, or anything else.
    for row in bank_statement:
        if row["debit"] <= 0 or row["txn_id"] in explained_debits:
            continue
        if "CHG" in row["narration"].upper():
            same_day = [t for t, m in match_by_txn.items()
                        if rows[t]["txn_date"] == row["txn_date"] and t not in reversed_by_settlement.values()]
            link = (f"most likely for credit {same_day[0]}, the only payout credit that day"
                    if len(same_day) == 1 else f"{len(same_day)} payout credits that day, so it can't be pinned to one")
            exceptions.append(_exception(
                "bank_row", row["txn_id"], "bank_charge_debit", _paise(row["debit"]),
                f"Bank charge of {_rs(_paise(row['debit']))} - {link}. Book it as a bank charge.",
                related_txn_ids=same_day if len(same_day) == 1 else [],
            ))
        else:
            exceptions.append(_exception(
                "bank_row", row["txn_id"], "unidentified_debit", _paise(row["debit"]),
                f"Debit of {_rs(_paise(row['debit']))} ('{row['narration']}') with no explanation.",
            ))

    return exceptions
