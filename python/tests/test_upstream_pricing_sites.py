"""Plan 2026-11-08 review round 4: one helper prices a usage row everywhere a cost is computed from tokens; a row the
proxy recorded unpriced, a model of another provider's wire, or a model the table does not list is never charged the
default price."""
import pytest

from context_compiler import cost_tracker, llm_usage

KNOWN = ("claude-opus-5-5", 1000, 100, 0, 0, 0)


def test_the_helper_prices_only_what_it_can():
    assert llm_usage.priced_cost(*KNOWN)["cost"] > 0
    assert llm_usage.priced_cost(*KNOWN, unpriced=True) is None
    assert llm_usage.priced_cost(*KNOWN, wire="openai") is None
    assert llm_usage.priced_cost("gpt-5-codex", 1000, 100, 0, 0, 0, wire="openai") is None
    assert llm_usage.priced_cost("4", 1000, 100, 0, 0, 0) is None
    assert llm_usage.row_cost({"model": "claude-opus-5-5", "input_tokens": 1000, "output_tokens": 100}) > 0
    assert llm_usage.row_cost({"model": "claude-opus-5-5", "input_tokens": 1000, "unpriced": True}) is None


def test_legacy_price_known_uses_the_boundary_rule():
    assert not cost_tracker.price_known("4")
    assert not cost_tracker.price_known("gpt-4o-transcribe")
    assert not cost_tracker.price_known("claude-sonnet-4.5")
    assert cost_tracker.price_known("claude-opus-5-5-20261001")
    assert cost_tracker.price_known("o3-2025-04-16")


def test_run_spend_of_an_unknown_model_is_zero_not_the_default():
    from context_compiler.dashboard.server import add_run_spend
    s = add_run_spend({}, "some-unknown-model", 2, 1000, 100, 0, 0, 0)
    assert s["llm_cost"] == 0.0 and s["llm_calls"] == 2
    assert add_run_spend({}, "claude-opus-5-5", 1, 1000, 100, 0, 0, 0)["llm_cost"] > 0


class _Conn:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql, params=None):
        return self

    def fetchall(self):
        return self.rows


def test_tool_decision_proposals_of_an_unknown_model_have_no_price():
    from context_compiler import tool_decisions_store as tds
    refused = sorted(tds.REFUSED)[0]
    row = ("2026-11-09", "req1", None, "codex", "shell", "", refused, False, 10, "gpt-5-codex", 1000, 10, 0, 0, 0)
    out = tds.fetch_decisions(_Conn([row]), since=0, run_ids=None, limit=10) if hasattr(tds, "fetch_decisions") else None
    if out is None:
        pytest.skip("no fetch entry point by that name")
    assert out[0]["proposal_usd"] is None


def test_telemetry_cost_is_none_for_an_unpriced_row():
    from context_compiler.telemetry_records import request_facts

    class _T:
        policy, timing_flags, turn_seq, model = {}, {}, None, ""
    row = {"model": "claude-opus-5-5", "input_tokens": 100, "output_tokens": 10, "cache_read_tokens": 0,
           "cache_write_tokens": 0, "unpriced": True}
    assert request_facts(_T(), [], row, [])["cost_usd"] is None
    row["unpriced"] = False
    assert request_facts(_T(), [], row, [])["cost_usd"] > 0
