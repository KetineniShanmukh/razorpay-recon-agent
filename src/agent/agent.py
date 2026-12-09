"""The investigating agent for hop C (M5b).

Runs after rules v2. It works through every item the rules left open - an
unexplained bank row or a payout with no credit - one case at a time. For
each case Claude investigates with read-only tools, then proposes actions.
Every action goes through Books (src/agent/books.py), which verifies it on
amounts, dates and open status before applying it. Claude never does the
arithmetic and can't talk its way into a wrong state.

A manual tool-use loop rather than the SDK tool runner: we need per-step
control - the step cap, routing actions through the verifier, and a full
trace of every call for the audit log and the dashboard.
"""

import json
from datetime import date, datetime, timedelta, timezone
from itertools import combinations

from src.agent.books import JOURNAL_ACCOUNTS, MAX_CHARGE_PAISE, Books

MODEL = "claude-opus-5-5"   # default; run_agent(model=...) can pick claude-sonnet-5-5 (half the price)
MAX_TOKENS = 16000          # thinking is always on and counts toward this; see llm_resolve.py
EFFORT = "medium"           # set explicitly: Opus 5.5's default, pinned so a default change can't move cost
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_STEPS = 10              # tool calls per case; hitting it means escalate, never guess
SEARCH_LIMIT = 25

SYSTEM_PROMPT = """You reconcile a company's bank statement against the payouts its payment gateway (Razorpay) says it sent.

Rules already matched what they could. You get one open item at a time: a bank row nobody has explained, or a payout whose money hasn't been found. Find out what it really is, then record it with one of the action tools.

What you need to know:
- Statements from different banks word things differently. Don't rely on exact wording - read the row, then check amounts and dates against the other records.
- A payout's credit can be a few rupees short (a bank charge deducted at source, at most Rs.50), can combine 2-3 payouts into one bulk credit, and can arrive days late.
- The bank sometimes returns a credit (a debit of exactly the same amount soon after) and the gateway re-sends it later. If the rules matched a payout to a credit that was later returned, use repoint_match.
- A bank charge debit goes to bank_charges. Interest from the bank goes to interest_income. Money from anyone other than the gateway goes to suspense_receipt.
- Only raise_dispute when you have checked that no open credit could be that payout's money.

How to work:
- Investigate with the search tools before acting. Use find_payout_combinations for any sum - never add amounts up yourself.
- Every action is checked by code. If one is rejected, read the reason; correct it only if the evidence supports a different action.
- If the evidence doesn't settle it, call escalate with what you found. A wrong action costs real money; an escalation costs a human a few minutes.
- You may close related items in the same case (for example the returned credit, its return debit and the re-credit together).
- When the item is recorded or escalated, stop and reply with one sentence summarising what you did."""


def _nullable(type_: str, description: str) -> dict:
    return {"type": [type_, "null"], "description": description}


def _tool(name: str, description: str, properties: dict) -> dict:
    return {"name": name, "description": description, "strict": True,
            "input_schema": {"type": "object", "properties": properties,
                             "required": list(properties), "additionalProperties": False}}


TOOLS = [
    _tool("get_bank_row", "One bank statement row with every column, plus its current status in the books.",
          {"txn_id": {"type": "string"}}),
    _tool("search_bank_rows", "Search the bank statement. Every filter is optional (null = no filter). Amounts in rupees.",
          {"date_from": _nullable("string", "YYYY-MM-DD"), "date_to": _nullable("string", "YYYY-MM-DD"),
           "amount_min": _nullable("number", "rupees"), "amount_max": _nullable("number", "rupees"),
           "text_contains": _nullable("string", "case-insensitive, matched against narration and ref_no"),
           "status": _nullable("string", "open, matched, journal or returned_pair")}),
    _tool("get_payout", "One gateway payout (settlement): amount, date, UTR and its current status.",
          {"settlement_id": {"type": "string"}}),
    _tool("search_payouts", "Search gateway payouts. Every filter is optional (null = no filter). Amounts in rupees.",
          {"date_from": _nullable("string", "YYYY-MM-DD"), "date_to": _nullable("string", "YYYY-MM-DD"),
           "amount_min": _nullable("number", "rupees"), "amount_max": _nullable("number", "rupees"),
           "status": _nullable("string", "open, matched or disputed")}),
    _tool("find_payout_combinations",
          "Open payouts (1 to 3) settled between the dates whose total is equal to the target, or above it by at most "
          "max_charge (a bank charge deducted at source). Code does the arithmetic.",
          {"target_rupees": {"type": "number"}, "date_from": {"type": "string"}, "date_to": {"type": "string"},
           "max_charge_rupees": {"type": "number", "description": "0 to 50"}}),
    _tool("match", "Record that a bank credit is the money for these payouts (one payout, or 2-3 for a bulk credit).",
          {"settlement_ids": {"type": "array", "items": {"type": "string"}}, "txn_id": {"type": "string"}}),
    _tool("repoint_match",
          "A payout is matched to a credit the bank later returned: move it to the later re-credit, and pair the "
          "returned credit with its return debit.",
          {"settlement_id": {"type": "string"}, "from_txn": {"type": "string"}, "return_txn": {"type": "string"},
           "to_txn": {"type": "string"}}),
    _tool("record_returned_credit", "Pair a credit with the debit that returned it, when no payout is matched to that credit.",
          {"credit_txn": {"type": "string"}, "return_txn": {"type": "string"}}),
    _tool("book_journal", "Book a bank row that isn't a payout to an account.",
          {"txn_id": {"type": "string"}, "account": {"type": "string", "enum": sorted(JOURNAL_ACCOUNTS)}}),
    _tool("raise_dispute", "Tell the gateway this payout's money never arrived.",
          {"settlement_id": {"type": "string"}}),
    _tool("escalate", "Leave the item for a human, with what you found.",
          {"item": {"type": "string"}, "reason": {"type": "string"}}),
]
ACTION_TOOLS = {"match", "repoint_match", "record_returned_credit", "book_journal", "raise_dispute", "escalate"}


def _paise(rupees: float) -> int:
    return int(round(rupees * 100))


class Workspace:
    """Read-only views over the books, plus the action gateway. One per statement."""

    def __init__(self, books: Books):
        self.books = books

    def _settled_on(self, sid: str) -> date:
        return datetime.fromtimestamp(self.books.settlements[sid]["created_at"], tz=timezone.utc).date()

    def row_view(self, txn_id: str) -> dict:
        r = self.books.rows[txn_id]
        return {"txn_id": txn_id, "date": r["txn_date"], "narration": r["narration"], "ref_no": r.get("ref_no", ""),
                "credit": r["credit"], "debit": r["debit"], **self.books.row[txn_id]}

    def payout_view(self, sid: str) -> dict:
        s = self.books.settlements[sid]
        return {"settlement_id": sid, "amount_rupees": s["amount"] / 100, "settled_on": self._settled_on(sid).isoformat(),
                "utr": s["utr"], **self.books.payout[sid]}

    def get_bank_row(self, txn_id):
        if txn_id not in self.books.rows:
            raise LookupError(f"no bank row {txn_id}")
        return self.row_view(txn_id)

    def get_payout(self, settlement_id):
        if settlement_id not in self.books.settlements:
            raise LookupError(f"no payout {settlement_id}")
        return self.payout_view(settlement_id)

    def search_bank_rows(self, date_from, date_to, amount_min, amount_max, text_contains, status):
        hits = []
        for t, r in self.books.rows.items():
            amount = r["credit"] or r["debit"]
            text = f"{r['narration']} {r.get('ref_no', '')}".upper()
            if ((date_from and r["txn_date"] < date_from) or (date_to and r["txn_date"] > date_to)
                    or (amount_min is not None and amount < amount_min) or (amount_max is not None and amount > amount_max)
                    or (text_contains and text_contains.upper() not in text)
                    or (status and self.books.row[t]["status"] != status)):
                continue
            hits.append(self.row_view(t))
        return {"count": len(hits), "rows": hits[:SEARCH_LIMIT], "truncated": len(hits) > SEARCH_LIMIT}

    def search_payouts(self, date_from, date_to, amount_min, amount_max, status):
        hits = []
        for sid, s in self.books.settlements.items():
            d, amount = self._settled_on(sid).isoformat(), s["amount"] / 100
            if ((date_from and d < date_from) or (date_to and d > date_to)
                    or (amount_min is not None and amount < amount_min) or (amount_max is not None and amount > amount_max)
                    or (status and self.books.payout[sid]["status"] != status)):
                continue
            hits.append(self.payout_view(sid))
        return {"count": len(hits), "payouts": hits[:SEARCH_LIMIT], "truncated": len(hits) > SEARCH_LIMIT}

    def find_payout_combinations(self, target_rupees, date_from, date_to, max_charge_rupees):
        max_charge = min(max(_paise(max_charge_rupees), 0), MAX_CHARGE_PAISE)
        target = _paise(target_rupees)
        pool = [sid for sid in self.books.settlements if self.books.payout[sid]["status"] == "open"
                and date_from <= self._settled_on(sid).isoformat() <= date_to]
        fits = []
        for size in (1, 2, 3):
            for combo in combinations(sorted(pool), size):
                gap = sum(self.books.settlements[s]["amount"] for s in combo) - target
                if 0 <= gap <= max_charge:
                    fits.append({"settlement_ids": list(combo), "total_rupees": (target + gap) / 100,
                                 "short_by_rupees": gap / 100})
        return {"count": len(fits), "combinations": fits[:10], "truncated": len(fits) > 10,
                "open_payouts_searched": len(pool)}

    def act(self, name: str, args: dict) -> dict:
        entry = self.books.apply({"type": name, **args})
        return {"accepted": entry["ok"], "reason": entry["reason"] or "applied"}

    def call(self, name: str, args: dict) -> tuple[dict, bool]:
        """Run one tool. Returns (result, is_error)."""
        try:
            if name in ACTION_TOOLS:
                return self.act(name, args), False
            if name in {"get_bank_row", "search_bank_rows", "get_payout", "search_payouts", "find_payout_combinations"}:
                return getattr(self, name)(**args), False
            return {"error": f"unknown tool {name}"}, True
        except (LookupError, TypeError, ValueError) as e:
            return {"error": str(e)}, True


def open_items(books: Books) -> list[tuple[str, str]]:
    """Work order: debits first (returns decide whether a match must move), then credits, then payouts
    (a dispute is only allowed once no open credit could be the money)."""
    debits = [("bank_row", t) for t, r in books.rows.items() if books.row[t]["status"] == "open" and r["debit"] > 0]
    credits = [("bank_row", t) for t, r in books.rows.items() if books.row[t]["status"] == "open" and r["credit"] > 0]
    payouts = [("payout", s) for s in books.settlements if books.payout[s]["status"] == "open"]
    return debits + credits + payouts


def _is_open(books: Books, kind: str, item_id: str) -> bool:
    return (books.row if kind == "bank_row" else books.payout)[item_id]["status"] == "open"


def _case_prompt(ws: Workspace, kind: str, item_id: str, hint: str | None) -> str:
    view = ws.row_view(item_id) if kind == "bank_row" else ws.payout_view(item_id)
    lines = [f"Open item ({'bank row' if kind == 'bank_row' else 'payout'}):", json.dumps(view)]
    if hint:
        lines.append(f"A keyword-based classifier labelled it: {hint}. It was written for one bank's wording and is "
                     f"often wrong on others - treat it as a lead, not a fact.")
    lines.append("Investigate and record it.")
    return "\n".join(lines)


def _usage(response) -> dict:
    u = response.usage
    return {"input": u.input_tokens, "output": u.output_tokens,
            "cache_read": getattr(u, "cache_read_input_tokens", 0) or 0,
            "cache_write": getattr(u, "cache_creation_input_tokens", 0) or 0}


def run_case(client, ws: Workspace, kind: str, item_id: str, hint: str | None = None, max_steps: int = MAX_STEPS,
             model: str = MODEL) -> dict:
    """Investigate one open item. Returns its trace; the books are updated through verified actions only."""
    messages = [{"role": "user", "content": _case_prompt(ws, kind, item_id, hint)}]
    trace = {"item": item_id, "kind": kind, "steps": [], "outcome": None, "summary": "", "served_by": [], "usage": []}
    steps = 0
    while True:
        response = client.beta.messages.create(
            model=model, max_tokens=MAX_TOKENS, output_config={"effort": EFFORT},   # explicit: Sonnet 5.5 defaults to high
            betas=[FALLBACK_BETA], fallbacks="default",
            # Two cache breakpoints. The explicit one on the system prompt caches tools + system, which are
            # identical across cases (without it, every case's first call re-wrote ~2.8k tokens - measured in
            # the seed 40 smoke test). The top-level one caches the growing conversation within a case.
            cache_control={"type": "ephemeral"},
            system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
            tools=TOOLS, messages=messages,
        )
        trace["served_by"].append(response.model)
        trace["usage"].append(_usage(response))

        if response.stop_reason in ("refusal", "max_tokens"):
            details = getattr(response, "stop_details", None)
            trace["outcome"] = f"stopped_{response.stop_reason}"
            trace["summary"] = f"model stopped ({response.stop_reason}"
            trace["summary"] += f", category {details.category})" if details is not None and getattr(details, "category", None) else ")"
            break
        tool_uses = [b for b in response.content if b.type == "tool_use"]
        if not tool_uses:
            trace["summary"] = "".join(b.text for b in response.content if b.type == "text").strip()
            trace["outcome"] = "still_open" if _is_open(ws.books, kind, item_id) else "closed"
            break

        # Keep the whole assistant turn (thinking blocks included) unchanged.
        messages.append({"role": "assistant", "content": response.content})
        results = []
        for block in tool_uses:
            steps += 1
            if steps > max_steps:
                result, is_error = {"error": f"step cap of {max_steps} reached; this case is being escalated"}, True
            else:
                result, is_error = ws.call(block.name, dict(block.input))
            trace["steps"].append({"tool": block.name, "input": dict(block.input), "result": result, "is_error": is_error})
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": json.dumps(result), "is_error": is_error})
        messages.append({"role": "user", "content": results})
        if steps > max_steps:
            trace["outcome"] = "step_cap"
            trace["summary"] = f"hit the {max_steps}-call cap"
            break
        # Once the item is recorded or escalated, the case is over: don't pay for a closing-summary call
        # (it was ~1 in 4.5 calls in the first sweep and changed no decision). The summary comes from the
        # accepted actions instead. Every tool call of this turn has already run, so related items it
        # closed in the same turn are kept.
        accepted = [s for s in trace["steps"][-len(tool_uses):]
                    if s["tool"] in ACTION_TOOLS and s["result"].get("accepted")]
        escalated = any(s["tool"] == "escalate" for s in accepted)
        if accepted and (not _is_open(ws.books, kind, item_id) or escalated):
            trace["outcome"] = "closed" if not _is_open(ws.books, kind, item_id) else "escalated"
            trace["summary"] = "; ".join(f"{s['tool']} {json.dumps(s['input'])}" for s in accepted)
            break

    if trace["outcome"] not in ("closed", "escalated") and _is_open(ws.books, kind, item_id):
        ws.books.apply({"type": "escalate", "item": item_id, "reason": f"agent: {trace['outcome']}: {trace['summary'][:200]}"})
    return trace


def run_agent(client, books: Books, hints: dict[str, str] | None = None, max_steps: int = MAX_STEPS,
              model: str = MODEL) -> list[dict]:
    """Work through every open item. Items an earlier case already closed are skipped."""
    ws, traces = Workspace(books), []
    for kind, item_id in open_items(books):
        if _is_open(books, kind, item_id):
            traces.append(run_case(client, ws, kind, item_id, (hints or {}).get(item_id), max_steps, model))
    return traces
