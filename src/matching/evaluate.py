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
