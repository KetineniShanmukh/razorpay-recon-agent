"""Baseline for job 2: the frozen hop C classifier's labels turned into template actions.

No judgment, no reading: each classifier type maps to one action. This is
what the agent must beat. It is as good as the classifier's keywords
(CHG, INT.PD, RETURN), which were written for the dev format only.
"""

from src.agent.books import Books

_JOURNAL = {"bank_charge_debit": "bank_charges", "interest_credit": "interest_income",
            "non_gateway_credit": "suspense_receipt"}


def propose_actions(books: Books, exceptions: list[dict]) -> list[dict]:
    """Actions in a sensible order. Books verifies each one; stale ones are simply rejected."""
    by_settlement = {e["id"]: e for e in exceptions if e["subject"] == "settlement"}
    actions = []
    # Returns first: they decide whether a match must move.
    for e in exceptions:
        if e["type"] != "reversal_debit":
            continue
        bounced = e["related_txn_ids"][0]
        status = books.row[bounced]
        if status["status"] == "open":
            actions.append({"type": "record_returned_credit", "credit_txn": bounced, "return_txn": e["id"]})
        elif status["status"] == "matched" and len(status["settlement_ids"]) == 1:
            sid = status["settlement_ids"][0]
            related = by_settlement.get(sid, {}).get("related_txn_ids", [])
            if len(related) == 2:
                actions.append({"type": "repoint_match", "settlement_id": sid, "from_txn": bounced,
                                "return_txn": e["id"], "to_txn": related[1]})
    for e in exceptions:
        t = e["type"]
        if t in _JOURNAL:
            actions.append({"type": "book_journal", "txn_id": e["id"], "account": _JOURNAL[t]})
        elif t == "credit_not_found":
            actions.append({"type": "raise_dispute", "settlement_id": e["id"]})
        elif t in ("short_credit_candidate", "short_bulk_credit_candidate"):
            actions.append({"type": "match", "settlement_ids": e["candidates"][0], "txn_id": e["related_txn_ids"][0]})
        elif t == "unidentified_gateway_credit" and len(e["candidates"]) == 1:
            actions.append({"type": "match", "settlement_ids": e["candidates"][0], "txn_id": e["id"]})
        elif t in ("ambiguous_candidates", "unidentified_debit", "unidentified_gateway_credit"):
            actions.append({"type": "escalate", "item": e["id"], "reason": f"classifier: {t}"})
    return actions
