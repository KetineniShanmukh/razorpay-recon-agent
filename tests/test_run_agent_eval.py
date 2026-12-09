"""Tests for the M6 sweep runner (no API calls)."""

import sys
from types import SimpleNamespace

import pytest

from src.agent.run_agent_eval import BudgetExceeded, SpendGuard, case_cost, main, run_job, summarize


def test_case_cost_uses_opus_5_5_prices():
    usage = [{"input": 1_000_000, "output": 0, "cache_read": 0, "cache_write": 0},
             {"input": 0, "output": 1_000_000, "cache_read": 1_000_000, "cache_write": 1_000_000}]
    assert case_cost(usage) == pytest.approx(4.0 + 20.0 + 0.20 + 5.0)


def _fake_client(output_tokens=1_000_000):
    usage = SimpleNamespace(input_tokens=0, output_tokens=output_tokens, cache_read_input_tokens=0, cache_creation_input_tokens=0)
    resp = SimpleNamespace(content=[SimpleNamespace(type="text", text="escalating")], stop_reason="end_turn",
                           model="fake", stop_details=None, usage=usage)
    return SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: resp)))


def test_spend_guard_refuses_calls_once_the_budget_is_used():
    guard = SpendGuard(_fake_client(), budget=30.0)
    guard.beta.messages.create()            # $20
    guard.beta.messages.create()            # $40: allowed to finish, it started under budget
    with pytest.raises(BudgetExceeded):
        guard.beta.messages.create()
    assert guard.spent == pytest.approx(40.0)


def test_a_job_scores_all_four_systems_and_an_idle_agent_changes_nothing():
    r = run_job(_fake_client(output_tokens=1), 0, "abbreviated")
    assert set(r["systems"]) == {"v1", "v2", "v2+templates", "v2+agent"}
    v2, agent = r["systems"]["v2"], r["systems"]["v2+agent"]
    assert {k: agent[k] for k in ("correct", "wrong", "open")} == {k: v2[k] for k in ("correct", "wrong", "open")}
    s = summarize([r])
    assert s["table"]["abbreviated"]["v2"]["total"] == v2["total"]
    assert s["agent"]["cases"] == len(r["traces"]) and s["agent"]["verifier_rejections"] == 0


def test_tuning_seeds_are_refused(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["run_agent_eval", "--seeds", "38-41"])
    with pytest.raises(SystemExit, match="tuning seeds"):
        main()
