# Upgrade Plan: Three-Way Reconciliation + Investigating Agent

Status: written 2026-10-16; M0–M3 built and the hop C benchmark frozen as of 2026-10-18 (see PROGRESS.md).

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

**Hop C: settlements ↔ bank** (mix frozen 2026-10-18 — see `tests/test_benchmark_freeze.py`)
| Break | Share | What happened | Frozen M3 rules |
|---|---|---|---|
| `clean` | 40% | UTR in narration, amount exact | 100% |
| `utr_missing` | 17% | Narration has no UTR | 100% (amount + date) |
| `utr_truncated` | 8% | Only part of the UTR | 100% (partial UTR) |
| `clubbed_credit` | 7% | Bank combined 2–3 payouts into one credit | 100% (subset-sum) |
| `clubbed_net_of_charge` | 6% | Bulk credit with a bank charge deducted at source, so no exact sum exists | **0%** (safe miss) |
| `credit_net_of_charge` | 6% | Single payout, no UTR, a few rupees short | **0%** (safe miss) |
| `delayed_credit` | 5% | Credit 4–8 days late | 100% (UTR) |
| `missing_credit` | 4% | Payout never arrived → true exception | 100% (left unmatched) |
| `bank_charge` | 3% | Separate charge debit to link back to its credit | credit 100%; debit unexplained |
| `reversed_recredit` | 4% | Credited with UTR, returned next day, re-credited later without UTR | **0% — confident wrong match** on the bounced credit |
| unrelated credits | 3 rows/seed | Interest, direct customer transfers → must not be matched | 0 false matches |

The first seven types were the original design. On them, rules scored 100% over 40 seeds, which left the agent no headroom. The three hard types were then added once and frozen *before any agent code*. Two types from the first draft were dropped as unrealistic at this scale: split credits (payout splits happen mainly at transfer limits far above these amounts) and same-amount collisions (daily payouts are sums of random payments, so equal totals don't occur naturally). **Measured baseline, 40 seeds: frozen rules 83.9% (787/938), 22 wrong matches (all reversal traps), 129 safe misses.** This number is mostly the share of hard noise, so it is a design parameter, not a finding. The agent is judged on the 151 hard cases (how many it resolves, whether it catches the reversal traps) and on not regressing anything the rules already get right. Caveat to state publicly: rules could be extended to cover these types too. The fair comparison is *frozen rules vs. agent on cases neither was tuned to*.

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

## Revised evaluation design (decided 2026-12-09, after M4)

**Why it changed:** M4 showed that every hard hop C case in the generator had exactly one correct near candidate. A one-line rule extension solves the hardened benchmark, so "agent beats the frozen rules" would be a rigged win: I design the generator, so every hard case I invent is one I can also write a rule for. The agent gets two honest jobs instead.

**Job 1: robustness on bank formats the rules were never written for (held-out test).**
- *Dev format:* today's statement (HDFC-style narration, `NEFT CR-RAZORPAY SOFTWARE PVT LTD-<UTR>`). The rules are developed and tuned only on this.
- *Rules v1* = the M3 rules (frozen). *Rules v2* = v1 plus the obvious extensions M4 revealed: ignore credits the bank returned, then match the re-credit; accept a credit short by a bank charge (Rs.50 or less) when the candidate is unique on both sides. v2 is the strongest rule baseline I can write *without seeing the held-out formats*.
- *Held-out formats:* 2-3 more bank statement styles (other banks' narration conventions, UTR placement, date and amount formatting), modelled on publicly documented narration patterns, not on what the rules handle.
- **Protocol (why this is fair even though I write both sides):** rules v1 and v2 and their dev-set numbers are committed *before* any held-out format code exists, so the git history proves the order. After that commit the rules are never touched again. Held-out results for all three systems are reported as they come, including any format where rules hold up and the agent does not.
- Accepted weakness, stated publicly: the held-out formats are still written by the same person. A blind writer would be stronger; noted as a limitation.

### M4.6 held-out formats: design and predictions (written before any format code)

Each format re-renders the *same* frozen dev statement: same rows, txn ids, dates and amounts, same ground truth. Only the text changes: narration wording and where the UTR sits. So any score change comes from wording, not from different data. The columns stay the same (plus an optional `ref_no`). Parsing different CSV layouts is a separate problem and out of scope.

How Indian bank statements really differ (the dimensions):
| Dimension | Dev (HDFC-style) | A: star-separated (SBI-style) | B: abbreviated (ICICI-style) | C: reference column |
|---|---|---|---|---|
| Credit narration | `NEFT CR-RAZORPAY SOFTWARE PVT LTD-<UTR>` | `BY TRANSFER-NEFT*<UTR>*RAZORPAY SOFTWARE*` | `NEFT-YESBN<UTR>-RAZORPAY SOFTWARE PRIVA` (fixed-width cut) | `NEFT INWARD-RAZORPAY SOFTWARE PVT LTD`, UTR in `ref_no` |
| Return wording | `NEFT RETURN-<UTR>-...` | `TO TRANSFER-NEFT RETURN*<UTR>*` | `NEFT RTN-<UTR>-BENEFICIARY ACCT CLOSED` | `NEFT REV-INWARD RETURN`, UTR in `ref_no` |
| Charge wording | `NEFT INWARD CHGS INCL GST` | `TO TRANSFER-NEFT CHGS` | `NEFT CHRG+GST` | `SERVICE CHARGES GST` |
| Truncated / missing UTR | kept exactly as in dev | same | same | same, in `ref_no` |

**Known bias, stated up front:** I know the frozen rules look for digits in the narration, the word RAZORPAY and the word RETURN. Every format keeps RAZORPAY: I have no evidence banks drop it, so removing it would just be me picking a failure. Format A changes only separators and is a control, where the rules *should* hold up. B and C change things real statements do change: the word for a return, and moving the UTR into a reference column.

**Predictions (dev: v1 83.9%, v2 100%; 40 seeds, 938 payouts):**
- A: v1 about 83.9%, v2 about 100%. Nothing the rules depend on changes.
- B: v1 about 83.9%. v2 falls to about 97.7%: it misses the word RTN, so it falls for all 22 reversal traps (22/938 = 2.3%).
- C: no UTR in the narration, so v1's stages 1-2 fail and everything falls back to amount + date. v1 loses the delayed credits (4-8 days late, 39 payouts) and anything without a unique exact amount, so well below dev, roughly 75-80%. v2 recovers the delayed credits through late_exact but misses REV, so about 97% (it loses the reversal traps).
- Overall prediction: **the rules mostly hold up on held-out formats.** The agent's measurable edge in job 1 is likely small (the reversal traps, plus whatever C costs). So job 2 (verified follow-up actions) has to carry the agent's value. This is written down now so the result can't be reframed afterwards.

### M5 design: actions, verifier, end-state scoring (2026-12-09)

**The fair baseline for job 2 exists too.** The frozen hop C classifier (unchanged since fc4bafe, which predates the formats) can drive *template* follow-up actions: a bank charge gets a journal entry, a missing credit gets a dispute, and so on. So "rules + templates" is the baseline the agent must beat, not "rules leave things open". That baseline relies on keywords (`CHG`, `INT.PD`, `RETURN`). On held-out wording, charges and reversal debits become `unidentified_debit` (measured: 29 + 22 rows per format in abbreviated and ref_column). That gap, plus v2's 22 wrong matches on reversal traps, is the agent's honest headroom.

**Actions** (the only ways any system, rules or agent, can change the books):
| Action | Code verifier checks (arithmetic and consistency only, never keywords) |
|---|---|
| `match(settlement_ids, txn_id)` | payouts and credit both open; credit = sum of payouts minus a charge of 0 to Rs.50; credit 0-10 days after the latest payout |
| `repoint_match(settlement_id, from_txn, return_txn, to_txn)` | payout currently matched to `from`; `return` is an open debit of exactly `from`'s amount, not before it; `to` is an open credit of exactly the payout amount, not before the return |
| `record_returned_credit(credit_txn, return_txn)` | both open, same amount, debit not before credit |
| `book_journal(txn_id, account)` | row open; `bank_charges` needs a debit; `interest_income` / `suspense_receipt` need a credit. Builds the balanced Dr/Cr entry itself |
| `raise_dispute(settlement_id)` | payout open, and **no open credit within 10 days that could be it** (exact, or short by a charge). A dispute about money that did arrive is rejected |
| `escalate(item, reason)` | always allowed; leaves the item open |

A rejected action changes nothing and is logged with the reason.

**End-state scoring (all systems, same scorer):** after applying actions, every payout and every bank row has a final status. The ground truth says what it should be: the payout matched to its true credit, or disputed if the money is missing; a returned credit and its return debit paired; a bank charge booked to bank_charges; interest to interest_income; another payer's credit to suspense_receipt. Each item is **correct**, **wrong** (a final status that is false: the costly kind) or **open** (left for a human: safe, but not done). Headline: correct %, wrong count, open count, per format.

**M5 order:** (a) actions + verifier + end-state scorer; (b) rules + templates baseline, measured on all 4 formats (free); (c) the agent: read-only tools, manual tool-use loop, fake-client tests; (d) live agent runs only after a cost estimate and the user's OK on spend.

**Agent tuning rule (decided before any live run):** the agent's prompt and tools may be adjusted only from runs on *dev-format seeds 40-49*. Those seeds are never in the reported evaluation, which uses seeds 0-9 (or 0-39) on all four formats. Any change after the first reported held-out run is logged, and the held-out numbers are re-run in full, never patched.

**Job 2: the follow-up work (what an analyst does after matching).** For each exception the classifier raises, the agent proposes an action: a journal entry for a bank charge or interest, a dispute to the gateway for a missing credit (quoting the UTR, amount and date), re-pointing a reversed match to its re-credit, or escalation. **Code verifies every action**: journal entries must balance to the paisa, every cited record must exist, and amounts must match the records. Scored against ground truth: correct action type, verified, and wrong-action rate (the costly one).

**Headline table (M6):** rows = rules v1, rules v2, rules v2 + agent; columns = dev-format accuracy, held-out-format accuracy (per format), wrong-match rate, follow-up actions correct and verified, cost per case.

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
| M4.5 | Rules v2 on the dev format; measure v1 vs v2; freeze both | Committed **before** any held-out format code |
| M4.6 | Held-out bank formats (2-3) + v1/v2 measured on them | Generator tests; rules numbers recorded untouched |
| M5 | Agent: tools, manual loop, verifier, trace, fake-client tests | Adversarial tests: verifier rejects a bad resolution; cap → escalate; no double claims |
| M6 | Eval harness: 3-system comparison, multi-seed, cost report | Real numbers in a table, mistakes listed |
| M7 | Dashboard money-trail + agent-trace views; README, pitch, application answers | Verified live in browser; deployed |
| M8 | Resubmit through the reopened form | Submitted |

## Explicitly out of scope
- Real bank file formats (MT940/CAMT), multi-currency, multiple gateways. (M4.6 varies *narration styles inside a CSV statement*, not file formats.)
- RAG. Revisit only after M6, if the eval shows a failure pattern that retrieval would plausibly fix.
- Any change to hop A beyond what the new pipeline needs.

## Open questions for the user
1. API spend ceiling for live eval sweeps (each sweep should cost on the order of a few dollars; a firm number gets set before M6).
2. OK to restructure `dashboard/app.py` into multiple pages (it's 357 lines and will grow a lot)?
