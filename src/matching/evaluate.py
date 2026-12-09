"""Scores the matching engine's output against the hidden ground-truth key.

This is what turns "match rate" from a self-reported number into a measured
one: for every ledger row we know the correct answer (from
synthetic_ledger.generate_ledger), so we can report real accuracy instead of
just "X rows got matched to something."

Duplicate pairs need group-level scoring, not row-level: when a ledger row
is duplicated, ground truth says both physical rows trace back to the same
real payment, but the *correct* reconciliation outcome is to match exactly
one of them and flag the other as a duplicate exception — not literally
match both. So rows sharing a true_payment_id are scored as a group: correct
if exactly one of them ended up matched and the rest ended up unresolved.
"""


def evaluate(results: list[dict], ground_truth: dict) -> dict:
    truth = {t["ledger_id"]: t for t in ground_truth["ledger_truth"]}
    results_by_id = {r["ledger_id"]: r for r in results}

    # Group ledger rows by the real payment they trace back to (covers duplicate pairs).
    groups: dict[str, list[str]] = {}
    for ledger_id, t in truth.items():
        if t["true_payment_id"] is not None:
            groups.setdefault(t["true_payment_id"], []).append(ledger_id)

    correct_matches = 0
    correctly_flagged_duplicate = 0
    incorrectly_unresolved = 0
    wrong_matches = 0
    mistakes = []

    for payment_id, ledger_ids in groups.items():
        matched_ids = [lid for lid in ledger_ids if results_by_id[lid]["payment_id"] == payment_id]

        if len(matched_ids) == 1:
            correct_matches += 1
            correctly_flagged_duplicate += len(ledger_ids) - 1
        elif len(matched_ids) == 0:
            incorrectly_unresolved += len(ledger_ids)
            for lid in ledger_ids:
                mistakes.append({
                    **results_by_id[lid], "true_payment_id": payment_id, "error_type": "missed_match",
                })
        else:
            # More than one ledger row claims the same true payment as matched —
            # a conflict-resolution bug, since the engine is supposed to enforce 1:1.
            wrong_matches += len(matched_ids)
            for lid in matched_ids:
                mistakes.append({
                    **results_by_id[lid], "true_payment_id": payment_id,
                    "error_type": "duplicate_conflict_not_resolved",
                })

    correctly_left_unresolved = 0
    false_positive_matches = 0
    for ledger_id, t in truth.items():
        if t["true_payment_id"] is not None:
            continue  # already scored above
        r = results_by_id[ledger_id]
        if r["payment_id"] is None:
            correctly_left_unresolved += 1
        else:
            false_positive_matches += 1
            mistakes.append({**r, "true_payment_id": None, "error_type": "false_positive"})

    total = len(results)
    total_correct = correct_matches + correctly_flagged_duplicate + correctly_left_unresolved
    accuracy = round(total_correct / total, 4) if total else 0.0

    return {
        "total_ledger_rows": total,
        "correct_matches": correct_matches,
        "correctly_flagged_duplicate": correctly_flagged_duplicate,
        "correctly_left_unresolved": correctly_left_unresolved,
        "incorrectly_unresolved": incorrectly_unresolved,
        "wrong_matches": wrong_matches,
        "false_positive_matches": false_positive_matches,
        "overall_accuracy": accuracy,
        "mistakes": mistakes,
    }


def evaluate_hop_b(findings: list[dict], ground_truth_3way: dict) -> dict:
    """Score hop B findings against the injected breaks.

    Each finding type is compared as a set of ids (payment ids for fee and
    unsettled checks, entity ids for refunds, chargebacks and pending items).
    Reported as precision (were the flags right?) and recall (did we catch
    them all?). A miss on a break is worse than a false alarm, and the
    mistakes list says which happened.

    Pending chargebacks are left out of `awaiting_payout`: an adjustment that
    hasn't hit a payout yet appears in no feed we receive, so no system could
    see it.
    """
    truth = ground_truth_3way["hop_b"]
    pending = set(truth["pending_negative_balance_ids"])
    truth_sets = {
        "fee_overcharge": {o["payment_id"] for o in truth["fee_overcharges"]},
        "unsettled_payment": set(truth["unsettled_payment_ids"]),
        "chargeback": {c["adjustment_id"] for c in truth["chargebacks"]} - pending,
        "refund_deduction": set(truth["refund_ids"]) - pending,
        "awaiting_payout": {i for i in pending if not i.startswith("adj_")},
    }
    key = {"fee_overcharge": "payment_id", "unsettled_payment": "payment_id"}

    by_type = {}
    mistakes = []
    for type_, expected in truth_sets.items():
        predicted = {f[key.get(type_, "entity_id")] for f in findings if f["type"] == type_}
        tp, fp, fn = expected & predicted, predicted - expected, expected - predicted
        by_type[type_] = {
            "truth": len(expected), "flagged": len(predicted), "correct": len(tp),
            "precision": round(len(tp) / len(predicted), 4) if predicted else 1.0,
            "recall": round(len(tp) / len(expected), 4) if expected else 1.0,
        }
        mistakes += [{"type": type_, "id": i, "error": "false_alarm"} for i in sorted(fp)]
        mistakes += [{"type": type_, "id": i, "error": "missed"} for i in sorted(fn)]

    # Break types we check for but never inject must stay silent on clean data.
    for f in findings:
        if f["type"] not in truth_sets:
            mistakes.append({"type": f["type"], "id": f["entity_id"], "error": "false_alarm"})

    return {"by_type": by_type, "mistakes": mistakes}


def evaluate_hop_c(output: dict, ground_truth_3way: dict) -> dict:
    """Score hop C payout -> bank credit matching against ground truth.

    Every payout gets one verdict:
    - correct:        matched to the right credit, or correctly left unmatched
                      when the money never arrived (missing_credit)
    - wrong_match:    matched to the wrong credit - the costly error, since it
                      hides a real problem behind a false "all good"
    - missed:         left unmatched though its credit is in the statement
                      (safe but leaves work for a human)
    Matching a credit that no payout explains (interest, a customer's direct
    transfer) is counted separately as a false positive.
    """
    truth = ground_truth_3way["hop_c"]
    predicted_txn = {sid: m["txn_id"] for m in output["matches"] for sid in m["settlement_ids"]}
    kinds = {r["txn_id"]: r["kind"] for r in truth["bank_rows"]}

    by_noise: dict[str, dict] = {}
    counts = {"correct": 0, "wrong_match": 0, "missed": 0}
    mistakes = []
    for t in truth["settlements"]:
        got, want = predicted_txn.get(t["settlement_id"]), t["bank_txn_id"]
        verdict = "correct" if got == want else ("missed" if got is None else "wrong_match")
        counts[verdict] += 1
        bucket = by_noise.setdefault(t["noise"], {"total": 0, "correct": 0})
        bucket["total"] += 1
        bucket["correct"] += verdict == "correct"
        if verdict != "correct":
            mistakes.append({"settlement_id": t["settlement_id"], "noise": t["noise"],
                             "error": verdict, "predicted_txn": got, "true_txn": want})

    false_positives = [m["txn_id"] for m in output["matches"] if kinds.get(m["txn_id"]) != "settlement_credit"]
    for txn_id in false_positives:
        mistakes.append({"txn_id": txn_id, "error": "false_positive"})

    total = len(truth["settlements"])
    return {
        **counts,
        "false_positives": len(false_positives),
        "accuracy": round(counts["correct"] / total, 4) if total else 1.0,
        "by_noise": by_noise,
        "mistakes": mistakes,
    }


# What the hop C classifier should call each injected situation.
_EXPECTED_PAYOUT_TYPE = {
    "credit_net_of_charge": "short_credit_candidate",
    "clubbed_net_of_charge": "short_bulk_credit_candidate",
    "reversed_recredit": "reversed_credit",
    "missing_credit": "credit_not_found",
}
_EXPECTED_ROW_TYPE = {
    "bank_charge": {"bank_charge_debit"},
    "reversal_debit": {"reversal_debit"},
    "unrelated_credit": {"interest_credit", "non_gateway_credit"},
    "settlement_credit": {"unidentified_gateway_credit"},  # only if the rules left it unplaced
}


def evaluate_hop_c_exceptions(exceptions: list[dict], hop_c_output: dict, ground_truth_3way: dict) -> dict:
    """Score the hop C classifier against ground truth.

    - label accuracy: does each leftover item get the type matching what
      really happened? Payouts the rules settled correctly must get no
      exception at all (anything else is a false alarm).
    - hint accuracy: where the classifier offers candidates or linked rows,
      do they contain the true answer? The agent starts from these.
    """
    truth = ground_truth_3way["hop_c"]
    payout_truth = {t["settlement_id"]: t for t in truth["settlements"]}
    row_truth = {r["txn_id"]: r for r in truth["bank_rows"]}
    by_id = {(e["subject"], e["id"]): e for e in exceptions}
    matched_txns = {m["txn_id"] for m in hop_c_output["matches"]}

    labels = {"correct": 0, "total": 0}
    hints = {"correct": 0, "total": 0}
    mistakes = []

    def _check_hint(e: dict, ok: bool) -> None:
        hints["total"] += 1
        hints["correct"] += ok
        if not ok:
            mistakes.append({"id": e["id"], "type": e["type"], "error": "hint_misses_truth"})

    for sid, t in payout_truth.items():
        e = by_id.get(("settlement", sid))
        want = _EXPECTED_PAYOUT_TYPE.get(t["noise"])
        if want is None:
            if e is not None:
                mistakes.append({"id": sid, "type": e["type"], "error": "false_alarm", "noise": t["noise"]})
            continue
        labels["total"] += 1
        got = e["type"] if e else None
        if got != want:
            mistakes.append({"id": sid, "error": "wrong_label", "noise": t["noise"], "got": got, "want": want})
            continue
        labels["correct"] += 1
        true_group = sorted(row_truth[t["bank_txn_id"]]["settlement_ids"]) if t["bank_txn_id"] else None
        if want in ("short_credit_candidate", "short_bulk_credit_candidate"):
            _check_hint(e, true_group in [sorted(c) for c in e["candidates"]]
                        and t["bank_txn_id"] in e["related_txn_ids"])
        elif want == "reversed_credit":
            _check_hint(e, t["bank_txn_id"] in e["related_txn_ids"])

    for txn_id, r in row_truth.items():
        e = by_id.get(("bank_row", txn_id))
        if r["kind"] in ("reversed_credit",) or (r["kind"] == "settlement_credit" and txn_id in matched_txns):
            continue  # explained via its payout or the rules' match
        labels["total"] += 1
        got = e["type"] if e else None
        if got not in _EXPECTED_ROW_TYPE[r["kind"]]:
            mistakes.append({"id": txn_id, "error": "wrong_label", "kind": r["kind"], "got": got})
            continue
        labels["correct"] += 1
        if got == "unidentified_gateway_credit":
            _check_hint(e, sorted(r["settlement_ids"]) in [sorted(c) for c in e["candidates"]])
        elif got == "bank_charge_debit" and e["related_txn_ids"]:
            _check_hint(e, e["related_txn_ids"] == [r["linked_txn_id"]])

    return {
        "label_accuracy": round(labels["correct"] / labels["total"], 4) if labels["total"] else 1.0,
        "labels": labels,
        "hint_accuracy": round(hints["correct"] / hints["total"], 4) if hints["total"] else 1.0,
        "hints": hints,
        "mistakes": mistakes,
    }


def expected_end_state(ground_truth_3way: dict, dev_bank_statement: list[dict]) -> dict:
    """What the books should look like when hop C is fully reconciled.

    dev_bank_statement is the original (dev-format) statement: row ids are the
    same in every format, and its wording tells interest apart from other
    payers' credits (scoring side only - systems never see this).
    """
    truth = ground_truth_3way["hop_c"]
    dev = {r["txn_id"]: r for r in dev_bank_statement}
    payout = {t["settlement_id"]: ({"status": "matched", "txn_id": t["bank_txn_id"]} if t["bank_txn_id"]
                                   else {"status": "disputed"}) for t in truth["settlements"]}
    returned_by = {r["linked_txn_id"]: r["txn_id"] for r in truth["bank_rows"] if r["kind"] == "reversal_debit"}
    row = {}
    for r in truth["bank_rows"]:
        k = r["kind"]
        if k == "settlement_credit":
            row[r["txn_id"]] = {"status": "matched", "settlement_ids": sorted(r["settlement_ids"])}
        elif k == "reversed_credit":
            row[r["txn_id"]] = {"status": "returned_pair", "pair": returned_by[r["txn_id"]]}
        elif k == "reversal_debit":
            row[r["txn_id"]] = {"status": "returned_pair", "pair": r["linked_txn_id"]}
        elif k == "bank_charge":
            row[r["txn_id"]] = {"status": "journal", "account": "bank_charges"}
        else:
            interest = dev[r["txn_id"]]["narration"].startswith("INT.PD")
            row[r["txn_id"]] = {"status": "journal", "account": "interest_income" if interest else "suspense_receipt"}
    return {"payout": payout, "row": row}


def evaluate_end_state(state: dict, ground_truth_3way: dict, dev_bank_statement: list[dict]) -> dict:
    """Score final books item by item: correct, wrong (a false final status), or open (left for a human)."""
    want = expected_end_state(ground_truth_3way, dev_bank_statement)
    counts = {"correct": 0, "wrong": 0, "open": 0}
    mistakes = []
    for side in ("payout", "row"):
        for item_id, expected in want[side].items():
            got = dict(state[side].get(item_id, {"status": "open"}))
            if "settlement_ids" in got:
                got["settlement_ids"] = sorted(got["settlement_ids"])
            if got["status"] == "open":
                counts["open"] += 1
            elif got == expected:
                counts["correct"] += 1
            else:
                counts["wrong"] += 1
                mistakes.append({"item": item_id, "side": side, "got": got, "want": expected})
    total = sum(counts.values())
    return {**counts, "total": total, "accuracy": round(counts["correct"] / total, 4) if total else 1.0,
            "mistakes": mistakes}
