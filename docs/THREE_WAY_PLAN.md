# Upgrade Plan: Three-Way Reconciliation + Investigating Agent

Status: **planning — nothing built yet** (written 2026-10-16).

## Why this upgrade

Today ReconIQ answers one question: *does every internal ledger row match a gateway payment?* On our own synthetic benchmark, stage 3 already reaches 100% accuracy on that question. That leaves an AI upgrade (e.g. RAG) nothing measurable to improve.

A real finance controller asks the harder question: **did the money actually arrive in the bank, and if not, where did it go?** That means following each rupee across three hops:

```
Internal ledger  ──A──  Gateway payments  ──B──  Settlements  ──C──  Bank statement
 (what we booked)       (what customers paid)    (what the gateway paid out)  (what arrived)
```

- **Hop A** is what exists today (ledger ↔ payments). It stays as is.
- **Hop B (new):** payments ↔ settlements. Was each captured payment actually paid out? Were the right fees charged? Were refunds and chargebacks deducted?
- **Hop C (new):** settlements ↔ bank statement. Did each payout land in the bank, for the right amount, with a traceable UTR?

The goal is a harder benchmark where rules alone *can't* get to 100%. On it, the agent has to earn its place with measured numbers, compared against a rules-only baseline and a single-prompt LLM baseline.

## Honest framing (what's real vs. synthetic)

- All data stays synthetic (no PAN → no Razorpay account). Every new file mirrors a real-world shape: Razorpay's Refund entity, Razorpay's settlement reconciliation report (per-transaction rows that carry `settlement_id`), and an Indian bank-statement CSV layout.
- **Correction to how I first pitched this:** in real life, Razorpay's settlement recon report *tells* you which payments went into which settlement. So hop B is mostly verification (fees, refunds, holds), not guessing. The genuinely hard matching problem sits in **hop C**. Banks sometimes club two payouts into one credit, truncate the UTR in the narration, or deduct charges. That's where the subset-sum search and the agent do real work.

## Data model

### Existing (kept)
| File | Notes |
|---|---|
| `payments.csv` | Razorpay Payment entity. Unchanged. |
| `internal_ledger.csv` | Unchanged. Hop A still uses it. |
| `settlements.csv` | Razorpay Settlement entity. **Fix needed:** refunded payments are currently settled in full and the refund is never deducted. Settlement amount becomes `gross − fees − tax − refunds − adjustments`. |

### New
| File | Shape (key fields) | Mirrors |
|---|---|---|
| `refunds.csv` | `id` (rfnd_…), `payment_id`, `amount` (paise), `created_at`, `status` | Razorpay Refund entity |
| `settlement_recon.csv` | one row per settled item: `entity_id`, `type` (`payment` / `refund` / `adjustment`), `amount`, `fee`, `tax`, `settlement_id`, `settlement_utr`, `settled_at` | Razorpay settlement recon report |
| `bank_statement.csv` | `txn_id`, `txn_date`, `value_date`, `narration` (e.g. `NEFT CR-RAZORPAY-UTR 123456789012`), `credit`, `debit`, `balance` (rupees) | Typical Indian current-account statement export |
| `fee_rate_card.json` | contracted fee % per payment method (+18% GST on fee) | The merchant's pricing agreement |
| `ground_truth_3way.json` | every injected break: which hop, which records, break type, correct resolution | Answer key, never shown to the engine |

### Break types to inject (each one is ground-truthed)

**Hop B: payments ↔ settlements**
| Break | What happened | Who should catch it |
|---|---|---|
| `unsettled_payment` | Captured payment never appears in any settlement past T+N (on hold) | Rules |
| `fee_overcharge` | Fee charged > rate card says | Rules (arithmetic) |
| `refund_deduction` | Settlement reduced by a refund that the internal ledger never booked | Rules detect it; agent explains it |
| `adjustment_deduction` | Chargeback/adjustment line reduces a settlement | Rules detect it; agent explains it |

**Hop C: settlements ↔ bank**
| Break | What happened | Who should catch it |
|---|---|---|
| `clean` | UTR in narration, amount exact | Rules (stage 1) |
| `utr_missing` / `utr_truncated` | Narration lacks the full UTR | Rules by amount + date; agent if ambiguous |
| `clubbed_credit` | Bank combined 2–3 payouts into one credit | Subset-sum (code), agent if several subsets fit |
| `bank_charge` | Credit is short by a small bank fee, booked as a separate debit row | Agent (has to find the debit row) |
| `delayed_credit` | Credit lands outside the normal T+2 window | Agent |
| `missing_credit` | Settlement processed, no bank credit at all | True exception, so escalate |
| `unrelated_credit` | Bank credit with no settlement behind it (interest, other income) | True exception, so must *not* be force-matched |

Noise rates get tuned so that **rules-only lands around 75–85% on hops B+C**. That gives the agent real headroom to show (or fail to show) value. If the agent doesn't beat the baselines, we report that honestly.

## Matching pipeline (new hops)

Same philosophy as hop A: **cheapest, most certain method first; AI only where judgment is needed.**

1. **Deterministic.** Hop B joins on `settlement_recon.entity_id`, then checks fees against the rate card and checks that settlement totals add up. Hop C uses an exact UTR in the narration plus an exact amount.
2. **Rule-based search.** Hop C, for rows without a UTR: amount + date window. Clubbed credits: a bounded subset-sum (combinations of up to 3 payouts within a ±3-day window, exact to the paisa). If exactly one subset fits, it's a match. If several fit, it's ambiguous and goes to stage 3. *This is a deliberate "no AI here" decision: arithmetic belongs in code.*
3. **Investigating agent.** Anything still unresolved becomes a "case." Here the agent replaces the current one-shot prompt.

## The agent (stage 3, redesigned)

**Why an agent now, when it wasn't needed before:** a hop-C case can't be shown in one prompt with three candidates. Resolving it can mean looking up the settlement, listing its recon lines, finding a refund, searching the bank for a matching debit, and testing a subset sum. The steps depend on what the previous step found. That's the "multi-step, hard to specify in advance" condition that justifies an agent.

**Tools (all read-only, all implemented in plain Python over the CSVs):**
| Tool | Purpose |
|---|---|
| `get_settlement(settlement_id)` | Settlement header |
| `list_settlement_items(settlement_id)` | Recon lines: payments, refunds, adjustments |
| `get_payment(payment_id)` / `get_refunds(payment_id)` | Drill into one payment |
| `expected_fee(payment_id)` | Rate-card fee, computed in code |
| `search_bank_transactions(date_from, date_to, amount_min, amount_max, narration_contains)` | Find credits/debits |
| `search_settlements(date_from, date_to, amount_min, amount_max)` | Reverse lookup |
| `find_subset_sum(target_paise, candidate_ids, tolerance_paise)` | Agent asks *code* to do the arithmetic, never does it in its head |
| `submit_resolution(...)` | **Terminal tool.** `decision` (`resolved` / `escalate`), the record links, `break_type`, `evidence` (list of record ids + amounts), `explanation` |

**Guardrails (these are the "failure recovery" story):**
- **Code verifies every resolution before accepting it.** The cited evidence amounts must actually sum to the gap being explained (to the paisa), and every cited record must exist. A resolution that fails verification is rejected and becomes an escalation, logged with the reason. The agent can't talk its way into a match.
- Already-claimed records can't be claimed again. The tool returns an error, the same idea as today's double-booking guard.
- Max ~10 tool calls per case. Hitting the cap means escalate, never guess.
- Refusal / max_tokens / malformed tool input are handled like today's stage 3: they become a logged escalation, never a crash.
- Full trace per case (every tool call, input, output, final decision) goes into the audit log and the dashboard.

**Implementation choices:**
- Model: `claude-opus-5-5`. This includes migrating the existing stage-3 code off `claude-opus-5`. Notes for that migration: thinking can't be disabled; effort defaults to `medium`, so set it explicitly; forced `tool_choice` returns a 400, so use `auto` + `strict: true` tools and steer from the prompt.
- **Manual tool-use loop**, not the SDK tool runner. The loop is small, and we need per-step control: the step cap, verifying `submit_resolution` before accepting it, and recording the trace. It's also easy to unit-test with a fake client, same as the existing `test_llm_resolve.py`.
- Refusal fallback via the server-side `fallbacks` parameter (opt-in).

## Evaluation (the headline numbers)

Run across multiple seeds, compared against the ground truth, with **three systems side by side**:
1. Rules only (stages 1–2)
2. Rules + single-prompt LLM (today's stage-3 style, adapted to hops B/C)
3. Rules + investigating agent

Metrics per system:
| Metric | Why it matters |
|---|---|
| Break detection recall / precision (per hop) | Did we find every problem, without crying wolf? |
| Auto-resolution rate | How much work is taken off a human |
| **Wrong auto-resolution rate** | The one that costs real money. Should be ~0, and it's the most important number |
| Escalation rate + escalation correctness | Escalating a true exception counts as *correct*, not as a failure |
| Verifier rejections | How often the guardrail caught the agent being wrong |
| Cost per case (₹/$), tool calls per case, latency | Is the agent worth what it costs? |

**Cost control:** live runs only when needed, with a cost estimate before each multi-seed sweep. CI and tests use a fake client plus recorded agent traces, so they need no API key, same as today.

## Product surface

- **Dashboard:** a new "Money trail" view. Pick any payment and see ledger row → payment → settlement → bank credit, with any break highlighted. A break queue grouped by hop and type. An agent-trace viewer (each tool call and the verifier verdict). The existing hop-A view stays.
- **README + form answers:** lead with the three-system comparison table. That's the 30-second-legible result.

## Milestones

Each milestone ends with a walkthrough of what was built, so the learning track happens *during* the build instead of after.

| # | Milestone | Done when |
|---|---|---|
| M0 | Groundwork: migrate stage 3 to `claude-opus-5-5`; fix refunds not deducted from settlements | Tests green, one live call verified |
| M1 | Data layer: refunds, recon report, rate card, bank statement generator, break injection, ground truth | Generator tests pass; break counts per type printed |
| M2 | Hop B rules: recon join, fee check, settlement-total check | Tests + measured detection on generated data |
| M3 | Hop C rules: UTR match, amount/date match, bounded subset-sum | Tests incl. ambiguous-subset cases |
| M4 | Break classifier for hops B/C (human-readable explanations) | Every unresolved item has a type + explanation |
| M5 | Agent: tools, manual loop, verifier, trace, fake-client tests | Adversarial tests: verifier rejects a bad resolution; cap → escalate; no double claims |
| M6 | Eval harness: 3-system comparison, multi-seed, cost report | Real numbers in a table, mistakes listed |
| M7 | Dashboard money-trail + agent-trace views; README, pitch, application answers | Verified live in browser; deployed |
| M8 | Resubmit through the reopened form | Submitted |

## Explicitly out of scope
- Real bank file formats (MT940/CAMT), multi-currency, multiple gateways.
- RAG. Revisit only after M6, if the eval shows a failure pattern that retrieval would plausibly fix.
- Any change to hop A beyond what the new pipeline needs.

## Open questions for the user
1. API spend ceiling for live eval sweeps (each sweep should cost on the order of a few dollars; a firm number gets set before M6).
2. OK to restructure `dashboard/app.py` into multiple pages (it's 357 lines and will grow a lot)?
