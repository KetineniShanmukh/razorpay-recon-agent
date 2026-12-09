"""Three-way reconciliation: payments -> settlements -> bank statement (hops B and C).

Everything here is free to run: the rule systems run live in the browser, and
the agent's results and traces are *recorded* from real API runs
(data/results/). This public page never calls the API.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import pandas as pd
import streamlit as st

from src.agent.books import Books
from src.agent.rules_followup import propose_actions
from src.exceptions.hop_c_classifier import classify_hop_c
from src.ingest.bank_formats import FORMATS, render_statement
from src.ingest.razorpay_style_generator import generate_payments
from src.ingest.settlement_chain import build_settlement_chain
from src.matching.evaluate import evaluate_end_state
from src.matching.hop_c import reconcile_hop_c
from src.matching.hop_c_v2 import reconcile_hop_c_v2

st.set_page_config(page_title="Three-way reconciliation", page_icon="🔗", layout="wide")

RECORDED = ROOT / "data" / "results" / "m6_sonnet.json"
FORMAT_LABELS = {
    "dev": "HDFC-style (the rules were written on this)",
    "star": "SBI-style separators (held out)",
    "abbreviated": "ICICI-style, 'RTN' for returns (held out)",
    "ref_column": "UTR in a reference column (held out)",
}
SYSTEM_LABELS = {
    "v1": "Rules v1",
    "v2": "Rules v2 (strongest frozen rules)",
    "v2+templates": "Rules v2 + template actions",
    "v2+agent": "Rules v2 + AI agent",
}


@st.cache_data
def load_recorded() -> dict | None:
    return json.loads(RECORDED.read_text(encoding="utf-8")) if RECORDED.exists() else None


@st.cache_data
def run_rules(seed: int, fmt: str) -> dict:
    chain = build_settlement_chain(generate_payments(n=80, seed=seed), seed=seed)
    truth, dev = chain["ground_truth"], chain["bank_statement"]
    bank = render_statement(dev, fmt)
    out_v2 = reconcile_hop_c_v2(chain["settlements"], bank)
    exceptions = classify_hop_c(chain["settlements"], bank, out_v2)
    scores = {
        "v1": evaluate_end_state(Books(chain["settlements"], bank, reconcile_hop_c(chain["settlements"], bank)).state(), truth, dev),
        "v2": evaluate_end_state(Books(chain["settlements"], bank, out_v2).state(), truth, dev),
    }
    templated = Books(chain["settlements"], bank, out_v2)
    for action in propose_actions(templated, exceptions):
        templated.apply(action)
    scores["v2+templates"] = evaluate_end_state(templated.state(), truth, dev)
    return {"bank": bank, "scores": scores, "exceptions": exceptions,
            "payouts": len(chain["settlements"]), "rows": len(bank)}


def score_row(name: str, s: dict) -> dict:
    return {"System": SYSTEM_LABELS[name], "Correct": f"{s['correct']}/{s['total']}",
            "Accuracy": f"{s['correct'] / s['total']:.1%}", "Wrong (costly)": s["wrong"], "Left for a human": s["open"]}


st.title("🔗 Three-way reconciliation")
st.markdown(
    "Did the money Razorpay says it paid out **actually land in the bank**? Every payout and every bank "
    "statement row has to end up correctly explained: matched to its payout, booked as a bank charge or "
    "interest, paired with the return that reversed it, or raised as a dispute because the money never arrived."
)
st.markdown(
    "Rules handle most of it. Then an **AI agent** investigates whatever is left, using search tools. "
    "Every action it takes is **checked by code** before it is applied: amounts must add up and dates must "
    "make sense. The agent can't talk its way into a wrong match."
)

# ---- 1. headline ------------------------------------------------------------------------------
st.header("1. The held-out test")
st.markdown(
    "Rules are written for one bank's wording. Real banks word things differently. I froze the rules "
    "(git history proves the order), and only *then* wrote statements in other banks' styles. "
    "So nobody could tune the rules to the test, me included."
)
recorded = load_recorded()
if recorded is None:
    st.info("Recorded agent results aren't bundled with this deployment.")
else:
    results = recorded["results"]
    totals = {}
    for r in results:
        for name, s in r["systems"].items():
            t = totals.setdefault(name, {"correct": 0, "wrong": 0, "open": 0, "total": 0})
            for k in t:
                t[k] += s[k]
    st.dataframe(pd.DataFrame([score_row(n, totals[n]) for n in SYSTEM_LABELS if n in totals]),
                 hide_index=True, use_container_width=True)
    traces = [t for r in results for t in r["traces"]]
    calls = sum(len(t["usage"]) for t in traces)
    cost = sum(r["agent_cost"] for r in results)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Statements (held-out wording)", len(results))
    c2.metric("Agent cases", len(traces))
    c3.metric("API calls per case", f"{calls / len(traces):.1f}")
    c4.metric("Cost per case", f"${cost / len(traces):.3f}")
    st.caption(
        f"Agent: {results[0]['model']} at medium effort, recorded runs. Seeds 0-3 × ICICI-style and reference-column "
        "wording, all verified to be the frozen benchmark data."
    )
    with st.expander("Read this before quoting the numbers"):
        st.markdown(
            "- **Small sample:** 8 statements. The reversal traps (a credit the bank returned, then re-sent) all come "
            "from one seed shown in two wordings, so that's really **2 distinct traps**.\n"
            "- On the original HDFC-style wording, rules + templates already score 100% across 40 seeds. "
            "The agent only ties there. Its value shows up when the wording changes.\n"
            "- The data is synthetic and I wrote the generator. The rule baselines, the verifier and the "
            "held-out formats are hash-frozen in the test suite, so none of them can be quietly adjusted.\n"
            "- 'Left for a human' is a safe outcome. **'Wrong'** is the costly one: money marked as received "
            "when it wasn't, or booked to the wrong account."
        )

# ---- 2. try it -------------------------------------------------------------------------------
st.header("2. Try the rules on any statement")
st.markdown("Free and instant: these run live. The agent's column appears for the recorded statements.")
c1, c2 = st.columns([1, 2])
seed = c1.number_input("Seed (which statement)", min_value=0, max_value=39, value=3, step=1)
fmt = c2.selectbox("Bank wording", FORMATS, index=FORMATS.index("abbreviated"), format_func=FORMAT_LABELS.get)
run = run_rules(int(seed), fmt)

rows = [score_row(n, run["scores"][n]) for n in ("v1", "v2", "v2+templates")]
job = next((r for r in (recorded or {}).get("results", []) if r["seed"] == seed and r["format"] == fmt), None)
if job:
    rows.append(score_row("v2+agent", job["systems"]["v2+agent"]))
st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
st.caption(f"{run['payouts']} payouts, {run['rows']} bank rows; every payout and every row is scored."
           + ("" if job else " No recorded agent run for this statement."))

wrong = run["scores"]["v2+templates"]["mistakes"]
if wrong:
    with st.expander(f"What rules + templates got wrong here ({len(wrong)})"):
        st.dataframe(pd.DataFrame([{"Item": m["item"], "Recorded as": json.dumps(m["got"]),
                                    "Should be": json.dumps(m["want"])} for m in wrong]),
                     hide_index=True, use_container_width=True)

with st.expander("The bank statement in this wording"):
    st.dataframe(pd.DataFrame(run["bank"])[["txn_id", "txn_date", "narration", "ref_no", "credit", "debit"]],
                 hide_index=True, use_container_width=True)

with st.expander(f"What the rule-based classifier says about the leftovers ({len(run['exceptions'])})"):
    st.dataframe(pd.DataFrame([{"Item": e["id"], "Type": e["type"], "Explanation": e["explanation"]}
                               for e in run["exceptions"]]), hide_index=True, use_container_width=True)

# ---- 3. agent traces --------------------------------------------------------------------------
st.header("3. Watch the agent work")
if not recorded:
    st.info("Recorded agent traces aren't bundled with this deployment.")
else:
    jobs = {f"Seed {r['seed']} · {FORMAT_LABELS[r['format']]}": r for r in
            sorted(recorded["results"], key=lambda r: (r["format"], r["seed"]))}
    labels = list(jobs)
    default = next((i for i, k in enumerate(labels) if k.startswith("Seed 3 · ICICI")), 0)
    job = jobs[st.selectbox("Statement", labels, index=default)]
    cases = {f"{t['item']} ({t['outcome']}, {len(t['steps'])} tool calls)": t for t in job["traces"]}
    case = cases[st.selectbox("Case (one open item)", list(cases))]
    for i, step in enumerate(case["steps"], 1):
        verdict = step["result"].get("accepted")
        icon = "✅" if verdict else ("❌" if verdict is False else "🔎")
        with st.expander(f"{icon} {i}. {step['tool']}", expanded=step["tool"] not in
                         ("get_bank_row", "search_bank_rows", "get_payout", "search_payouts", "find_payout_combinations")):
            st.markdown("**Input**")
            st.json(step["input"])
            st.markdown("**Result**" + (" (from the code verifier)" if verdict is not None else ""))
            st.json(step["result"])
    st.caption(f"Served by {', '.join(sorted(set(case['served_by'])))}. Outcome: {case['outcome']}. "
               "A case ends as soon as its item is recorded.")
