"""Tests for the hop C investigating agent, with a scripted fake client (no API key, no cost)."""

from datetime import datetime, timezone
from types import SimpleNamespace

from src.agent.agent import MAX_STEPS, MODEL, TOOLS, Workspace, open_items, run_agent, run_case
from src.agent.books import Books
from src.matching.hop_c_v2 import reconcile_hop_c_v2


# ---- fake client --------------------------------------------------------------------------------
def _tool_use(name, **inp):
    _tool_use.n += 1
    return SimpleNamespace(type="tool_use", id=f"tu_{_tool_use.n}", name=name, input=inp)
_tool_use.n = 0


def _text(t):
    return SimpleNamespace(type="text", text=t)


def _thinking():
    return SimpleNamespace(type="thinking", thinking="", signature="sig")


def _resp(*blocks, stop_reason=None, model=MODEL, stop_details=None):
    if stop_reason is None:
        stop_reason = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
    usage = SimpleNamespace(input_tokens=1000, output_tokens=200, cache_read_input_tokens=800, cache_creation_input_tokens=0)
    return SimpleNamespace(content=list(blocks), stop_reason=stop_reason, model=model, usage=usage, stop_details=stop_details)


class FakeClient:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.responses.pop(0)


# ---- a reversal trap in held-out (ICICI-style) wording ------------------------------------------
def _setl(sid, day, amount_paise, utr):
    return {"id": sid, "amount": amount_paise, "utr": utr,
            "created_at": int(datetime(2026, 9, day, tzinfo=timezone.utc).timestamp())}


def _row(txn_id, day, narration, credit=0.0, debit=0.0):
    return {"txn_id": txn_id, "txn_date": f"2026-09-{day:02d}", "narration": narration, "ref_no": "",
            "credit": credit, "debit": debit, "balance": 0.0}


def _trap_books():
    settlements = [_setl("s1", 3, 1_000_000, "111122223333")]
    bank = [_row("b1", 3, "NEFT-YESBN111122223333-RAZORPAY SOFTWARE", credit=10_000.00),
            _row("r1", 4, "NEFT RTN-111122223333-BENEFICIARY ACCT C", debit=10_000.00),
            _row("b2", 9, "NEFT-RAZORPAY SOFTWARE PRIVATE LIMITED", credit=10_000.00),
            _row("c1", 9, "NEFT CHRG+GST", debit=11.80)]
    out = reconcile_hop_c_v2(settlements, bank)
    assert out["matches"][0]["txn_id"] == "b1", "frozen v2 falls for the trap: it doesn't know the word RTN"
    return Books(settlements, bank, out)


def test_agent_repoints_the_trap_and_books_the_charge_through_the_verifier():
    books = _trap_books()
    client = FakeClient([
        _resp(_thinking(), _tool_use("search_bank_rows", date_from="2026-09-04", date_to=None, amount_min=10_000,
                                     amount_max=10_000, text_contains=None, status="open")),
        _resp(_tool_use("repoint_match", settlement_id="s1", from_txn="b1", return_txn="r1", to_txn="b2")),
        _resp(_tool_use("book_journal", txn_id="c1", account="bank_charges")),
    ])
    traces = run_agent(client, books)
    assert len(client.calls) == 3 and client.responses == [], "no closing-summary call once an item is recorded"

    assert [t["item"] for t in traces] == ["r1", "c1"], "b2 was closed by the r1 case, so it is skipped"
    assert all(t["outcome"] == "closed" for t in traces)
    assert books.payout["s1"] == {"status": "matched", "txn_id": "b2"}
    assert books.row["b1"] == {"status": "returned_pair", "pair": "r1"}
    assert books.row["c1"] == {"status": "journal", "account": "bank_charges"}
    assert books.journal_balanced()
    assert traces[0]["steps"][1]["result"] == {"accepted": True, "reason": "applied"}


def test_a_wrong_action_is_rejected_and_the_reason_goes_back_to_the_model():
    books = _trap_books()
    before = books.state()
    client = FakeClient([
        _resp(_tool_use("book_journal", txn_id="r1", account="interest_income")),   # a debit can't be interest
        _resp(_tool_use("escalate", item="r1", reason="unsure")),
    ])
    trace = run_case(client, Workspace(books), "bank_row", "r1")
    rejected = trace["steps"][0]["result"]
    assert rejected["accepted"] is False and "not a credit" in rejected["reason"]
    sent_back = client.calls[1]["messages"][-1]["content"][0]
    assert "not a credit" in sent_back["content"]
    assert books.state() == before
    assert trace["outcome"] == "escalated" and len(client.calls) == 2
    assert [e["action"]["type"] for e in books.log] == ["book_journal", "escalate"], "escalated once, not twice"


def test_step_cap_stops_the_case_and_escalates():
    books = _trap_books()
    looping = [_resp(_tool_use("get_bank_row", txn_id="r1")) for _ in range(MAX_STEPS + 1)]
    trace = run_case(FakeClient(looping), Workspace(books), "bank_row", "r1")
    assert trace["outcome"] == "step_cap"
    assert len(trace["steps"]) == MAX_STEPS + 1 and trace["steps"][-1]["is_error"]
    assert books.row["r1"]["status"] == "open"
    assert books.log[-1]["action"]["type"] == "escalate" and books.log[-1]["ok"]


def test_refusal_and_max_tokens_become_escalations_not_crashes():
    for reason, details in (("refusal", SimpleNamespace(category="cyber", explanation="x")), ("max_tokens", None)):
        books = _trap_books()
        trace = run_case(FakeClient([_resp(stop_reason=reason, stop_details=details)]), Workspace(books), "bank_row", "r1")
        assert trace["outcome"] == f"stopped_{reason}"
        assert books.row["r1"]["status"] == "open"
        assert books.log[-1]["action"]["type"] == "escalate"
    assert "cyber" in run_case(FakeClient([_resp(stop_reason="refusal", stop_details=SimpleNamespace(category="cyber"))]),
                               Workspace(_trap_books()), "bank_row", "r1")["summary"]


def test_request_shape_for_opus_5_5():
    client = FakeClient([_resp(_text("Escalating."))])
    run_case(client, Workspace(_trap_books()), "bank_row", "r1")
    call = client.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["output_config"] == {"effort": "medium"}
    assert call["betas"] == ["server-side-fallback-2026-07-01"] and call["fallbacks"] == "default"
    assert "thinking" not in call, "thinking can't be disabled on Opus 5.5; leave it at the default"
    assert "tool_choice" not in call, "forced tool_choice is a 400 on Opus 5.5"
    assert call["system"][0]["cache_control"] == {"type": "ephemeral"}, "tools + system cached across cases"
    for tool in call["tools"]:
        assert tool["strict"] is True
        schema = tool["input_schema"]
        assert schema["additionalProperties"] is False and set(schema["required"]) == set(schema["properties"])


def test_assistant_turns_go_back_unchanged_including_thinking_blocks():
    first = _resp(_thinking(), _text("Let me look."), _tool_use("get_bank_row", txn_id="r1"))
    client = FakeClient([first, _resp(_text("Escalating."))])
    run_case(client, Workspace(_trap_books()), "bank_row", "r1")
    assert client.calls[1]["messages"][1] == {"role": "assistant", "content": first.content}


def test_fallback_model_is_recorded_in_the_trace():
    trace = run_case(FakeClient([_resp(_text("ok"), model="claude-opus-4-8")]), Workspace(_trap_books()), "bank_row", "r1")
    assert trace["served_by"] == ["claude-opus-4-8"]


def test_read_tools():
    ws = Workspace(_trap_books())
    assert ws.search_bank_rows(None, None, None, None, "chrg", None)["rows"][0]["txn_id"] == "c1"
    assert ws.search_bank_rows(None, None, None, None, None, "open")["count"] == 3
    assert ws.search_payouts(None, None, None, None, "matched")["payouts"][0]["txn_id"] == "b1"
    result, is_error = ws.call("delete_everything", {})
    assert is_error
    result, is_error = ws.call("get_payout", {"settlement_id": "nope"})
    assert is_error and "no payout" in result["error"]


def test_payout_combinations_are_found_by_code_within_the_charge_limit():
    settlements = [_setl("s1", 1, 1_000_000, "1" * 12), _setl("s2", 2, 2_500_000, "2" * 12), _setl("s3", 2, 700_000, "3" * 12)]
    ws = Workspace(Books(settlements, [], {"matches": []}))
    fits = ws.find_payout_combinations(34_976.40, "2026-09-01", "2026-09-02", 50)["combinations"]
    assert fits == [{"settlement_ids": ["s1", "s2"], "total_rupees": 35_000.0, "short_by_rupees": 23.6}]
    # Rs.200 short: more than any bank charge. Asking for a Rs.500 limit must not stretch the cap.
    assert ws.find_payout_combinations(34_800.00, "2026-09-01", "2026-09-02", 500)["combinations"] == [], \
        "the charge limit is capped at Rs.50 whatever the model asks for"


def test_open_items_put_debits_first_and_payouts_last():
    books = _trap_books()
    books.payout["s1"] = {"status": "open"}
    assert open_items(books) == [("bank_row", "r1"), ("bank_row", "c1"), ("bank_row", "b2"), ("payout", "s1")]


def test_every_tool_is_documented():
    assert len({t["name"] for t in TOOLS}) == len(TOOLS)
    assert all(t["description"] for t in TOOLS)


def test_a_case_that_ends_without_acting_is_escalated_by_code():
    books = _trap_books()
    trace = run_case(FakeClient([_resp(_text("Not sure what this is."))]), Workspace(books), "bank_row", "r1")
    assert trace["outcome"] == "still_open" and books.row["r1"]["status"] == "open"
    assert books.log[-1]["action"]["type"] == "escalate"


def test_model_can_be_switched_to_sonnet_with_effort_still_medium():
    client = FakeClient([_resp(_text("Escalating."), model="claude-sonnet-5-5")])
    run_case(client, Workspace(_trap_books()), "bank_row", "r1", model="claude-sonnet-5-5")
    assert client.calls[0]["model"] == "claude-sonnet-5-5"
    assert client.calls[0]["output_config"] == {"effort": "medium"}, "Sonnet 5.5 defaults to high; pin medium"
