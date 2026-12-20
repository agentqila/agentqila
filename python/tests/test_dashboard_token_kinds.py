"""The dashboard keeps LLM token kinds apart (uncached input, cache read, cache write 5m/1h, output), never shows
AQ compression figures as LLM tokens, prices one compression saving one way, and prices every call by its own
model. Pure helpers of dashboard/server.py and llm_usage; no database."""
from datetime import datetime, timezone

import pytest

from context_compiler.dashboard.server import (_run_spend, _span_compression, add_run_spend, ask_first_payload,
                                               cost_payload)
from context_compiler.llm_usage import context_fill, cost_of


def test_run_spend_reports_each_kind_with_its_cost_per_model():
    s = {}
    add_run_spend(s, "claude-opus-5-5", 3, 1_000_000, 100_000, 2_000_000, 500_000, 200_000)
    add_run_spend(s, "claude-sonnet-5-5", 1, 1_000_000, 0, 0, 0, 0)
    r = _run_spend(s)
    assert (r["llm_input_tokens"], r["llm_cache_read_tokens"], r["llm_cache_write_tokens"],
            r["llm_cache_write_1h_tokens"], r["llm_output_tokens"]) == (2_000_000, 2_000_000, 500_000, 200_000, 100_000)
    assert r["llm_total_input_tokens"] == 4_500_000  # output not included, 1h part not counted twice
    assert r["llm_cost_input"] == pytest.approx(4.00 + 2.00)  # each model's own input price
    assert r["llm_cost_cache_read"] == pytest.approx(0.40)
    assert r["llm_cost_cache_write"] == pytest.approx(0.3 * 5.00 + 0.2 * 8.00)
    assert r["llm_cost_output"] == pytest.approx(2.00)
    whole = (cost_of("claude-opus-5-5", 1_000_000, 100_000, 2_000_000, 500_000, 200_000)["cost"]
             + cost_of("claude-sonnet-5-5", 1_000_000, 0)["cost"])
    assert r["llm_cost"] == round(whole, 4) and r["llm_calls"] == 4
    assert r["llm_cost"] == pytest.approx(sum(r[k] for k in ("llm_cost_input", "llm_cost_cache_read",
                                                             "llm_cost_cache_write", "llm_cost_output")), abs=1e-4)
    assert r["cache_hit_rate"] == round(2_000_000 / 4_500_000, 3)


def test_run_without_usage_has_no_kinds():
    r = _run_spend(None)
    assert r["llm_cost"] is None and r["llm_input_tokens"] is None and r["llm_total_input_tokens"] is None


def test_span_compression_is_one_estimate_or_none():
    assert _span_compression(None) == {"compression_usd_saved": None, "compression_tokens_saved": None,
                                       "compression_requests": 0}
    assert _span_compression((2, 0.0123456789, 900)) == {"compression_usd_saved": 0.012346,
                                                         "compression_tokens_saved": 900, "compression_requests": 2}


def test_api_cost_uses_compression_usd_saved_not_a_list_price():
    out = cost_payload((10_000, 4_000, 6_000), (3, 0.0042, 5_500))
    assert out["savings"] == out["compression_usd_saved"] == 0.0042
    assert (out["content_before_cc_tokens"], out["content_after_cc_tokens"], out["tokens_saved"]) == (10_000, 4_000, 6_000)
    assert "cost_without_cc" not in out  # the gpt-4o-mini pricing path is gone
    assert cost_payload(None, None)["savings"] == 0.0


def test_ask_first_run_cost_prices_each_model_separately():
    t = datetime(2026, 10, 17, tzinfo=timezone.utc)
    ev = (7, t, "s1", "shadow", "would_ask", 0.8, 40, ["q"])
    rows = [ev + ("claude-opus-5-5", 2, 1_000_000, 0, 0, 0, 0),
            ev + ("claude-haiku-5-5", 1, 1_000_000, 0, 0, 0, 0),
            (8, t, "s2", "shadow", "passed", 0.1, 90, []) + (None, 0, 0, 0, 0, 0, 0)]
    out = ask_first_payload(rows)
    e7, e8 = out["events"]
    # Before: MAX(model) priced all 2M tokens as claude-opus-5-5 ($8.00); each model at its own price is $4.10.
    assert e7["run_cost"] == round(4.00 + 0.10, 4) and e7["run_llm_calls"] == 3
    assert (e8["run_cost"], e8["run_llm_calls"]) == (0.0, 0)
    assert out["counts"] == {"would_ask": 1, "passed": 1}


def test_context_fill_uses_the_latest_calls_total_input_and_the_real_window():
    f = context_fill("claude-opus-5-5", 2_000, 150_000, 8_000)
    assert (f["tokens"], f["window"], f["pct"]) == (160_000, 1_000_000, 16.0)  # Claude 5.x: 1M window
    assert context_fill("claude-opus-5-5-20261001", 1, 0, 0)["window"] == 1_000_000
    assert context_fill("claude-haiku-4-5", 2_000, 150_000, 8_000)["pct"] == 80.0  # Claude 4.x: 200k
    assert context_fill("claude-haiku-5-5", 1)["window"] is None  # not in the model list: no gauge
    unknown = context_fill("gpt-4o", 5_000)
    assert (unknown["tokens"], unknown["window"], unknown["pct"]) == (5_000, None, None)  # no guessed window
    assert context_fill("claude-opus", 1)["window"] is None  # family alias: not a known model
    assert context_fill("claude-opus-5-7", 1)["window"] is None  # no fuzzy match onto claude-opus-5


def test_span_context_counts_each_piece_once_and_keeps_the_real_fill_apart():
    """The classic span view: AQ content from distinct pieces, the context gauge from the latest LLM call; no CES,
    attention weights, guessed 128k window or canned recommendations."""
    from context_compiler.dashboard.server import span_context
    rows = [("system", "system", 22_843, 22_843, 159, 159, "p1", False), ("tool", "Read", 4_000, 1_000, 3, 3, "p2", True)]
    fill = context_fill("claude-opus-5-5", 1_000, 120_000, 9_000)
    out = span_context(rows, fill)
    assert out["distinct"]["content"] == 26_843 and out["distinct"]["after"] == 23_843
    assert out["distinct"]["sent_content"] == 22_843 * 159 + 12_000  # the old, per-row figure, kept for comparison
    assert out["llm_context"]["tokens"] == 130_000 and out["llm_context"]["pct"] == 13.0
    assert [(p["id"], p["stored"]) for p in out["pieces"]] == [("p1", False), ("p2", True)]
    for gone in ("efficiency_score", "attention_weights", "recommendations", "window_size", "utilization_pct", "gaps"):
        assert gone not in out
    assert span_context([], None)["distinct"]["content"] == 0
