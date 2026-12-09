"""M6: the four-system comparison on hop C, live.

Systems, all scored on the same final books by evaluate_end_state:
  v1            frozen M3 rules
  v2            frozen strong rules
  v2+templates  v2, then the frozen classifier's labels turned into template actions
  v2+agent      v2, then the investigating agent on everything left open

Formats: dev plus the three held-out formats (src/ingest/bank_formats.py).
Seeds 0-9 by default: the reported set. Tuning seeds 40-49 are never used here.

Saves after every (seed, format) job, so a crash or the spend guard loses
nothing and a re-run resumes. Every agent trace is kept.

    python -m src.agent.run_agent_eval --seeds 0-9 --budget 15 --out data/results/m6_sweep.json
"""

import argparse
import json
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# $ per million tokens. Cache writes are 1.25x input (5-minute cache).
PRICES = {
    "claude-opus-5-5": {"input": 4.0, "output": 20.0, "cache_read": 0.20, "cache_write": 5.0},
    "claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_read": 0.10, "cache_write": 2.5},
}
PRICE_PER_MTOK = PRICES["claude-opus-5-5"]
SYSTEMS = ("v1", "v2", "v2+templates", "v2+agent")


def case_cost(usage: list[dict], model: str = "claude-opus-5-5") -> float:
    p = PRICES[model]
    return sum(u["input"] * p["input"] + u["output"] * p["output"]
               + u["cache_read"] * p["cache_read"] + u["cache_write"] * p["cache_write"]
               for u in usage) / 1e6


class SpendGuard:
    """Wraps the client; refuses new calls once the budget is spent (a call in flight still finishes)."""

    def __init__(self, client, budget: float, already_spent: float = 0.0, model: str = "claude-opus-5-5"):
        self.client, self.budget, self.spent, self.lock = client, budget, already_spent, threading.Lock()
        self.model = model
        self.beta = type("Beta", (), {"messages": type("Messages", (), {"create": self._create})()})()

    def _create(self, **kwargs):
        with self.lock:
            if self.spent >= self.budget:
                raise BudgetExceeded(f"spend guard: ${self.spent:.2f} of ${self.budget:.2f} used")
        response = self.client.beta.messages.create(**kwargs)
        u = response.usage
        cost = case_cost([{"input": u.input_tokens, "output": u.output_tokens,
                           "cache_read": u.cache_read_input_tokens or 0, "cache_write": u.cache_creation_input_tokens or 0}],
                         self.model)
        with self.lock:
            self.spent += cost
        return response


class BudgetExceeded(RuntimeError):
    pass


# generate_payments seeds Python's global `random` and Faker's class-level seed. Two threads generating at
# once interleave their draws and silently produce data that is NOT the frozen benchmark (found 2026-12-09:
# the first live sweep ran 4 workers without this lock). Generation is cheap, so it is serialised; only the
# agent's API calls run in parallel.
_GENERATE_LOCK = threading.Lock()


def build_job_data(seed: int) -> dict:
    from src.ingest.razorpay_style_generator import generate_payments
    from src.ingest.settlement_chain import build_settlement_chain
    with _GENERATE_LOCK:
        return build_settlement_chain(generate_payments(n=80, seed=seed), seed=seed)


def run_job(client, seed: int, fmt: str, model: str = "claude-opus-5-5") -> dict:
    from src.agent.agent import run_agent
    from src.agent.books import Books
    from src.agent.rules_followup import propose_actions
    from src.exceptions.hop_c_classifier import classify_hop_c
    from src.ingest.bank_formats import render_statement
    from src.matching.evaluate import evaluate_end_state
    from src.matching.hop_c import reconcile_hop_c
    from src.matching.hop_c_v2 import reconcile_hop_c_v2

    chain = build_job_data(seed)
    truth, dev = chain["ground_truth"], chain["bank_statement"]
    bank = render_statement(dev, fmt)
    out_v1 = reconcile_hop_c(chain["settlements"], bank)
    out_v2 = reconcile_hop_c_v2(chain["settlements"], bank)
    exceptions = classify_hop_c(chain["settlements"], bank, out_v2)

    def score(books):
        s = evaluate_end_state(books.state(), truth, dev)
        return {k: s[k] for k in ("correct", "wrong", "open", "total")} | {"mistakes": s["mistakes"]}

    result = {"seed": seed, "format": fmt, "model": model, "data": "frozen", "systems": {}}
    result["systems"]["v1"] = score(Books(chain["settlements"], bank, out_v1))
    result["systems"]["v2"] = score(Books(chain["settlements"], bank, out_v2))

    templated = Books(chain["settlements"], bank, out_v2)
    for action in propose_actions(templated, exceptions):
        templated.apply(action)
    result["systems"]["v2+templates"] = score(templated)

    agent_books = Books(chain["settlements"], bank, out_v2)
    traces = run_agent(client, agent_books, {e["id"]: e["type"] for e in exceptions}, model=model)
    result["systems"]["v2+agent"] = score(agent_books) | {"journal_balanced": agent_books.journal_balanced()}
    result["traces"] = traces
    result["agent_cost"] = sum(case_cost(t["usage"], model) for t in traces)
    return result


def summarize(results: list[dict]) -> dict:
    table = {}
    for r in results:
        for system, s in r["systems"].items():
            row = table.setdefault(r["format"], {}).setdefault(system, {"correct": 0, "wrong": 0, "open": 0, "total": 0})
            for k in row:
                row[k] += s[k]
    traces = [t for r in results for t in r["traces"]]
    steps = [s for t in traces for s in t["steps"]]
    return {
        "table": table,
        "agent": {
            "cases": len(traces),
            "cost": round(sum(r["agent_cost"] for r in results), 3),
            "api_calls": sum(len(t["usage"]) for t in traces),
            "tool_calls": len(steps),
            "verifier_rejections": sum(1 for s in steps if s["result"].get("accepted") is False),
            "outcomes": {o: sum(1 for t in traces if t["outcome"] == o) for o in sorted({t["outcome"] for t in traces})},
            "served_by": sorted({m for t in traces for m in t["served_by"]}),
        },
    }


def main() -> None:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    import anthropic

    from src.ingest.bank_formats import FORMATS

    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", default="0-9")
    ap.add_argument("--formats", default=",".join(FORMATS))
    ap.add_argument("--budget", type=float, default=15.0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--out", default="data/results/m6_sweep.json")
    ap.add_argument("--model", default="claude-opus-5-5", choices=sorted(PRICES))
    args = ap.parse_args()
    lo, _, hi = args.seeds.partition("-")
    seeds = list(range(int(lo), int(hi or lo) + 1))
    if any(s >= 40 for s in seeds):
        raise SystemExit("seeds 40+ are tuning seeds and never part of the reported evaluation")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    saved = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {"results": []}
    done = {(r["seed"], r["format"]) for r in saved["results"]}
    jobs = [(s, f) for f in args.formats.split(",") for s in seeds if (s, f) not in done]
    if any(r.get("model", "claude-opus-5-5") != args.model for r in saved["results"]):
        raise SystemExit(f"{out} holds results from another model; use a separate --out per model")
    guard = SpendGuard(anthropic.Anthropic(), args.budget, sum(r["agent_cost"] for r in saved["results"]), args.model)
    print(f"{len(done)} jobs already saved, {len(jobs)} to run; budget ${args.budget:.2f}, spent so far ${guard.spent:.2f}", flush=True)

    lock = threading.Lock()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(run_job, guard, s, f, args.model): (s, f) for s, f in jobs}
        for fut in as_completed(futures):
            s, f = futures[fut]
            try:
                r = fut.result()
            except BudgetExceeded as e:
                print(f"  seed {s} {f}: not saved - {e}", flush=True)
                continue
            with lock:
                saved["results"].append(r)
                saved["summary"] = summarize(saved["results"])
                out.write_text(json.dumps(saved, indent=1, default=str), encoding="utf-8")
            a = r["systems"]["v2+agent"]
            print(f"  seed {s} {f:12} agent {a['correct']}/{a['total']} wrong={a['wrong']} open={a['open']} "
                  f"cases={len(r['traces'])} ${r['agent_cost']:.3f}  (total ${guard.spent:.2f})", flush=True)

    summary = saved.get("summary") or summarize(saved["results"])
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
