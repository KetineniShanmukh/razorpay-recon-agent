# Multi-Source Reconciliation + Exception Intelligence Engine

Built for the **Razorpay AI Buildathon 2026: Track 04 (AI Finance Controller)**.

It follows the money end to end: **internal ledger → Razorpay payments → settlement payouts → the
company's bank statement**. Rules do the bulk of the matching. An **investigating AI agent** then
handles what the rules leave behind, and **every action it takes is verified by code** before it
touches the books. Every number below is measured against a hidden answer key, including the ones
that don't flatter the agent.

**Live demo:** https://razorpay-recon-agent-bfar8jdwabaejt6qrj9u7u.streamlit.app/ (two pages:
ledger ↔ payments, and the three-way reconciliation with recorded agent traces)
**Repo:** https://github.com/KetineniShanmukh/razorpay-recon-agent

## The result in one table

Bank statements on wording the rules were **never written for** (ICICI-style, and a statement that
puts the UTR in a separate reference column). Every payout and every bank row must end up
correctly explained:

| System | Correct (372 items, 8 statements) | **Wrong** (costly) | Left for a human |
|---|---|---|---|
| Rules v1 | 262 (70.4%) | 8 | 102 |
| Rules v2: strongest rules I could write, frozen before the test existed | 318 (85.5%) | 8 | 46 |
| Rules v2 + template follow-up actions | 346 (93.0%) | **10** | 16 |
| **Rules v2 + AI agent** (Claude Sonnet 5.5) | **372 (100%)** | **0** | **0** |

Agent cost: **$0.012 per case** (3.2 API calls per case, 0 actions rejected by the verifier).

The decisive cases are **reversal traps**: the bank returns a payout's credit and the gateway
re-sends it later. Rules and templates matched those payouts to the money that bounced. The agent
read the return line, checked amounts and dates, and moved each payout to its re-credit, and the
verifier accepted it.

**Read this before quoting it.** The sample is 8 statements. The traps come from one seed shown in
two wordings, so that's **2 distinct traps**. On the original wording, rules + templates already
score 100% and the agent only ties. The data is synthetic and I wrote the generator. That's why the
evaluation is built the way it is (next section).

## How the evaluation was kept honest

This is the part I'd most like a reviewer to read.

1. **My first benchmark was too easy, and I said so.** After hardening the bank-statement noise, my
   own classifier showed that every hard case had exactly one correct candidate. So a one-line rule
   extension would solve it. When you design the generator, every hard case you invent is one you
   can also write a rule for. "Agent beats rules" on that data would have been rigged.
2. **So the test changed to what really breaks rules: different wording.** I wrote the strongest
   rules I could (v2, 100% on the original wording across 40 seeds) and **froze them**. Their
   source hashes are pinned in [`tests/test_benchmark_freeze.py`](tests/test_benchmark_freeze.py).
   Only *then* did I write held-out bank formats. Git history shows the order.
3. **Predictions were committed before the formats existed** ([plan doc](docs/THREE_WAY_PLAN.md)):
   strong rules would mostly survive new wording and lose only the reversal traps. Every measured
   number landed inside its predicted range (40 seeds: 100 / 97.7 / 97.7%). That meant the agent's headroom was small.
   I wrote that down before running it, so the result couldn't be reframed afterwards.
4. **The baseline the agent must beat is not "rules leave things open".** It's rules + template
   actions driven by a rule-based classifier (also frozen). That baseline scores 100% on the
   original wording.
5. **Every action, by any system, goes through one verifier** ([`src/agent/books.py`](src/agent/books.py)).
   It checks amounts, dates and open status, never keywords, and it is frozen too. A rejected
   action changes nothing. A dispute is refused while any open credit could still be that payout's
   money.
6. **Agent tuning is only allowed on separate seeds (40-49)**, never on the reported ones.
7. **Bugs found in my own evaluation are reported, not hidden.** For example, parallel jobs were
   silently generating non-benchmark data because of shared random state. I found it, fixed it, and
   added a test that fails without the fix. Affected runs are labelled in the results file. The
   full log is in [PROGRESS.md](PROGRESS.md).

## The problem

Every payment should appear in the company's ledger. Every payment should be in a Razorpay
settlement, with the right fee deducted. Every settlement should land in the bank. In practice none
of it lines up cleanly:
- typos and late dates in the ledger
- fees that don't match the rate card
- refunds netted out of payouts
- several payouts combined into one bulk credit
- bank charges deducted at source
- narrations truncated or worded differently by each bank
- credits the bank bounces back and the gateway re-sends
- payouts that never arrive

Someone has to work out what matches, what doesn't, and *why*.

## About the data

All data is synthetic and described as such everywhere (the brief permits synthetic data).
Payments use Razorpay's real API field names and shapes (`amount` in paise, `created_at` Unix time,
method-specific fields, `fee`/`tax`). The live API needs PAN-based KYC, which isn't available here.
Settlements and the settlement recon report follow Razorpay's documented settlement entities. The
bank statement is a realistic Indian current-account CSV with free-text narrations.

Every generator also writes a **ground-truth answer key** (what really matches what, and which noise
was injected). It is kept out of the engine entirely and used only for scoring. The noise mix,
generator output and Faker version are frozen and fingerprinted, so the benchmark can't drift while
the agent is being built.

## How it works

```mermaid
flowchart TD
    L[Internal ledger] -->|hop A| P[Razorpay payments]
    P -->|hop B| S[Settlement payouts]
    S -->|hop C| K[Bank statement]
    K --> R[Rules v2: UTR, partial UTR, amount + date,<br/>bulk subset-sum, returned credits, net-of-charge]
    R --> X{Left open?}
    X -->|yes| AG[AI agent: read-only search tools<br/>+ 6 action tools]
    AG --> V[Code verifier: amounts, dates, open status]
    V -->|accepted| B[Books: matched / journal / returned pair / disputed]
    V -->|rejected, reason sent back| AG
    X -->|no| B
```

- **Hop A: ledger ↔ payments** (the original project). Deterministic match, then fuzzy match, then
  conflict resolution, then an exception classifier, then a single-prompt Claude call for
  judgment cases. 93-99% from rules across 9 seeds, 100% with Claude on seed 42.
- **Hop B: payments ↔ settlements** ([`src/matching/hop_b.py`](src/matching/hop_b.py)). Rules only,
  by design: these are exact joins and arithmetic. It catches fee overcharges against the rate
  card, unsettled payments and refunds, chargebacks, and settlement totals that don't add up.
  **0 mistakes over 40 seeds.**
- **Hop C: settlements ↔ bank** ([`src/matching/hop_c.py`](src/matching/hop_c.py),
  [`hop_c_v2.py`](src/matching/hop_c_v2.py)). Rules from most to least certain. Then an exception
  classifier explains every leftover in plain English ([`hop_c_classifier.py`](src/exceptions/hop_c_classifier.py)).
- **The agent** ([`src/agent/agent.py`](src/agent/agent.py)). One case per open item: debits first,
  then credits, then payouts. It investigates with read-only tools (bank rows including the
  reference column, payouts, and a payout-combination finder, so it never adds numbers itself).
  Then it records a decision with an action tool, and the decision goes through the verifier.
  Guardrails: 10-tool-call cap per case; refusals, `max_tokens` and the cap all become logged
  escalations; a full trace of every call is kept. Built as a manual tool-use loop on the Claude
  API with strict tool schemas, explicit effort, server-side refusal fallbacks and prompt caching.

## Measured results

| Hop C, 40 seeds | Original wording | SBI-style | ICICI-style | UTR in ref column |
|---|---|---|---|---|
| Rules v1, payouts matched | 83.9% | 83.9% | 83.9% | 79.7% |
| Rules v2, payouts matched | 100% | 100% | 97.7% | 97.7% |
| Rules v2 + templates, all items correct | 100% | 98.2% | 93.9% | 92.1% |

Live agent runs (recorded in [`data/results/`](data/results/)):
- **Sonnet 5.5, 8 held-out statements:** 372/372, 0 wrong (the table at the top).
- **Opus 5.5, original wording, 10 statements:** 0 wrong decisions. It ties rules + templates,
  which is expected, since that's the wording the rules were written for. (4 of these 10 ran on
  non-benchmark data because of the bug in point 7; each comparison is still valid, and they're
  labelled.)

**Cost.** Sonnet 5.5 at medium effort costs about $0.012 per case; Opus 5.5 about $0.03. A
statement leaves about 5 open items, so the agent costs roughly 6 cents per statement on Sonnet.
Caching the shared prompt across cases cut the cost per case by a sixth. That came from reading the
usage numbers, not from guessing.

## Dashboard

- **Page 1, ledger ↔ payments:** generate or upload data, run the pipeline, filter results, see the
  exception breakdown and the stage-3 audit trail, download reports. Stage 3 makes real API calls,
  so it sits behind an anti-abuse passcode: **`buildathon2026`** (not a secret, use it freely).
- **Page 2, three-way reconciliation:** the held-out table above; the rules run live on any of 40
  seeds × 4 bank wordings (free and instant); and an **agent trace viewer**, where every tool call,
  input, result and verifier verdict of the recorded runs can be stepped through. This page never
  calls the API.

## Running it locally

```bash
git clone https://github.com/KetineniShanmukh/razorpay-recon-agent.git
cd razorpay-recon-agent
python -m venv .venv
.venv\Scripts\activate       # Windows; `source .venv/bin/activate` on macOS/Linux
pip install -r requirements.txt
streamlit run dashboard/app.py
```

Command line:

```bash
python -m src.matching.run_eval -n 80 --seed 3        # all three hops, rules only, free
pytest tests/                                          # 301 tests, no API key needed
# Live agent runs cost money: needs ANTHROPIC_API_KEY in .env, and --budget is a hard stop
python -m src.agent.run_agent_eval --model claude-sonnet-5-5 --seeds 0-3 \
    --formats abbreviated,ref_column --budget 0.80 --out data/results/my_run.json
```

## Docker + CI

```bash
docker build -t razorpay-recon-agent .
docker run -p 8501:8501 razorpay-recon-agent
```

GitHub Actions runs the full suite on every push. No API key is needed: agent tests use a scripted
fake client. CI then builds the Docker image and polls a running container's health endpoint. The
suite includes adversarial verifier tests and freeze tests. Every guardrail was mutation-checked:
the bug was injected on purpose to confirm a test catches it. Twice a test didn't, and the test
was fixed.

## Project structure

```
src/
  ingest/       payments, ledger, settlements, bank statement, held-out bank formats
  matching/     hop A engine, hop B, hop C rules v1/v2, evaluation against ground truth
  exceptions/   hop A and hop C classifiers
  agent/        books + verifier, template baseline, the agent, the live eval runner
  reporting/    loaders + report builder for the dashboard
dashboard/      Streamlit app (pages/ holds the three-way page)
data/results/   recorded live agent runs, with every trace
tests/          301 tests
docs/           the upgrade plan, including the predictions made before measuring
```

## Status

Three-way reconciliation, the verified agent, and the held-out evaluation are built and measured.
The obvious next step is more held-out statements (n=8 is small); it's limited only by API credit.
Full build log with every decision and mistake: [PROGRESS.md](PROGRESS.md).
