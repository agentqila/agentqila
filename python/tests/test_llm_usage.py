"""Real per-request LLM cost from Anthropic's usage numbers, including prompt caching."""
import pytest

from context_compiler.cost_tracker import get_pricing
from context_compiler.llm_usage import cost_of


def test_current_claude_models_have_their_own_pricing():
    assert get_pricing("claude-opus-5-5")["input"] == 4.00
    assert get_pricing("claude-opus-5-5")["cached_input"] == 0.20
    assert get_pricing("claude-sonnet-5-5")["input"] == 2.00
    assert get_pricing("claude-fable-5-1")["input"] == 10.00


def test_cache_reads_are_cheap_and_reported_as_savings():
    # 1M tokens read from cache, nothing else: $0.20 instead of $4.00.
    c = cost_of("claude-opus-5-5", input_tokens=0, output_tokens=0, cache_read=1_000_000)
    assert c["cost"] == pytest.approx(0.20)
    assert c["cost_without_cache"] == pytest.approx(4.00)
    assert c["cache_savings"] == pytest.approx(3.80)


def test_cache_writes_cost_a_premium():
    c = cost_of("claude-opus-5-5", input_tokens=0, output_tokens=0, cache_write=1_000_000)
    assert c["cost"] == pytest.approx(5.00)  # 1.25x input
    assert c["cache_savings"] == pytest.approx(-1.00)


def test_one_hour_cache_writes_cost_twice_input():
    # 1M total writes, 400k of them to the 1-hour cache: 600k x $5 + 400k x $8.
    c = cost_of("claude-opus-5-5", input_tokens=0, output_tokens=0,
                cache_write=1_000_000, cache_write_1h=400_000)
    assert c["cost"] == pytest.approx(0.6 * 5.00 + 0.4 * 8.00)
    assert c["cost_without_cache"] == pytest.approx(4.00)


def test_one_hour_rate_per_model_and_clamped_to_total():
    assert cost_of("claude-sonnet-5-5", 0, 0, cache_write=1_000_000,
                   cache_write_1h=1_000_000)["cost"] == pytest.approx(4.00)
    assert cost_of("claude-haiku-4-5", 0, 0, cache_write=1_000_000,
                   cache_write_1h=5_000_000)["cost"] == pytest.approx(2.00)


def test_old_rows_without_split_keep_five_minute_pricing():
    assert cost_of("claude-opus-5-5", 0, 0, cache_write=1_000_000, cache_write_1h=0)["cost"] == pytest.approx(5.00)


def test_usage_row_records_one_hour_split():
    from context_compiler.llm_usage import usage_row
    r = usage_row("claude-opus-5-5", {
        "input_tokens": 3, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 100,
        "cache_creation": {"ephemeral_5m_input_tokens": 30, "ephemeral_1h_input_tokens": 70},
        "output_tokens": 5})
    assert (r["cache_write_tokens"], r["cache_write_1h_tokens"]) == (100, 70)
    old = usage_row("m", {"cache_creation_input_tokens": 9})
    assert (old["cache_write_tokens"], old["cache_write_1h_tokens"]) == (9, 0)
    odd = usage_row("m", {"cache_creation": "nope", "input_tokens": None})
    assert (odd["input_tokens"], odd["cache_write_1h_tokens"]) == (0, 0)


def test_cache_health_prices_one_hour_misses():
    from datetime import datetime, timedelta
    from context_compiler.llm_usage import cache_health
    t = datetime(2026, 1, 1)
    base = {"model": "claude-opus-5-5", "input_tokens": 0, "output_tokens": 0}
    calls = [{**base, "time": t, "cache_read_tokens": 1000, "cache_write_tokens": 0},
             {**base, "time": t + timedelta(seconds=10), "cache_read_tokens": 0,
              "cache_write_tokens": 1_000_000, "cache_write_1h_tokens": 1_000_000}]
    assert cache_health(calls, [])["miss_cost"] == pytest.approx(8.00)


def test_full_request():
    c = cost_of("claude-opus-5-5", input_tokens=1_000, output_tokens=2_000,
                cache_read=100_000, cache_write=5_000)
    expected = (1_000 * 4 + 100_000 * 0.20 + 5_000 * 5 + 2_000 * 20) / 1e6
    assert c["cost"] == pytest.approx(expected)


def test_cost_of_equals_sum_of_cost_parts_across_models_and_one_hour_writes():
    from context_compiler.llm_usage import cost_of, cost_parts
    for model in ("claude-opus-5-5", "claude-sonnet-4-5", "claude-haiku-4-5", "gpt-4o", "unknown-model"):
        for args in ((10, 20, 300, 400, 100), (0, 0, 0, 5000, 5000), (1000, 50, 0, 0, 0), (5, 5, 5, 10, 99)):
            got = cost_of(model, *args)
            assert abs(got["cost"] - sum(cost_parts(model, *args).values())) < 1e-12
            assert abs(got["cache_savings"] - (got["cost_without_cache"] - got["cost"])) < 1e-12


def test_cause_helpers_match_miss_cause_wording():
    from datetime import datetime, timedelta
    from context_compiler.llm_usage import (CAUSE_HISTORY_CHANGED, CAUSE_SYSTEM_CHANGED, advice_for, cause_expired,
                                            cause_model_changed, miss_cause, recache_usd, cache_write_prices)
    from context_compiler.cost_tracker import get_pricing
    t = datetime(2026, 10, 12, 12, 0)
    prev = {"model": "a", "time": t, "cache_read_tokens": 0, "cache_write_tokens": 100, "cache_write_1h_tokens": 0}
    miss = {"model": "a", "time": t + timedelta(minutes=9), "cache_read_tokens": 0, "cache_write_tokens": 100}
    assert miss_cause(prev, miss, []) == cause_expired(540, 300) == "cache expired: 9 min idle (cache lasts 5 min)"
    assert miss_cause(prev, {**miss, "model": "b"}, []) == cause_model_changed("a", "b")
    assert miss_cause(prev, {**miss, "time": t + timedelta(minutes=1)}, []) == CAUSE_SYSTEM_CHANGED
    assert miss_cause(prev, {**miss, "time": t + timedelta(minutes=1), "cache_read_tokens": 5,
                             "cache_write_tokens": 100}, []) == CAUSE_HISTORY_CHANGED
    p, (w5, w1) = get_pricing("claude-opus-5-5"), cache_write_prices("claude-opus-5-5")
    assert recache_usd("claude-opus-5-5", 1_000_000, False) == w5 - p["cached_input"]
    assert recache_usd("claude-opus-5-5", 1_000_000, True) == w1 - p["cached_input"]
    assert recache_usd("claude-opus-5-5", -5, True) == 0
    assert "60 minutes" in advice_for(cause_expired(4000, 3600), 3600)
    assert advice_for("something else", 300) == ""


# ── token kinds kept apart (dashboard display model) ──

def _fixture_cases():
    import json
    from pathlib import Path
    return json.loads((Path(__file__).parent / "fixtures" / "usage_rows.json").read_text(encoding="utf-8"))["cases"]


def test_usage_row_matches_the_shared_fixture_rust_and_node_read_too():
    """RM4: tests/fixtures/usage_rows.json is also checked by crates/cc-rules/tests/usage.rs and
    sdk/nodejs/test/budget.test.js. Every row maps the same with its family and by shape alone, and prices to the
    hand-computed micro-dollar figure (Python's cost_of and the Rust budget book's charge)."""
    from context_compiler import budgets
    from context_compiler.llm_usage import cost_of, usage_row
    cases = _fixture_cases()
    assert len(cases) >= 30
    assert {c["family"] for c in cases} == {"anthropic", "openai_chat", "openai_responses"}
    book = budgets.Book()
    assert book.set_prices(budgets.prices_json()) == {"ok": True}
    for c in cases:
        for fam in (c["family"], ""):
            r = usage_row(c["model"], c["usage"], family=fam)
            assert r == {"model": c["model"], **c["row"]}, (c["name"], fam)
        cost = cost_of(c["model"], r["input_tokens"], r["output_tokens"], r["cache_read_tokens"],
                       r["cache_write_tokens"], r["cache_write_1h_tokens"])["cost"]
        assert round(cost * 1e6) == c["micros"], c["name"]
        got = book.charge("ws_rm4", c["model"], c["usage"], 1_791_779_400.0, family=c["family"])
        assert got == {"ok": True, "micros": c["micros"]}, c["name"]
        if c["family"] == "openai_responses":
            u = c["usage"]
            assert r["input_tokens"] + r["cache_read_tokens"] == max(int(u.get("input_tokens") or 0), 0), c["name"]
            assert r["output_tokens"] == max(int(u.get("output_tokens") or 0), 0), c["name"]


# R2-1: the chat and Anthropic rows and costs the deleted Python twin (llm_usage._is_openai_usage + its mapping) gave,
# recorded from that twin before it was replaced by the `_core.usage_row` binding: (name, family, model, usage,
# [input, cache_read, cache_write, cache_write_1h, output], cost in micro-dollars from cost_of). Frozen: never
# regenerate them from the binding.
TWIN_ROWS = [
    ('anthropic plain', 'anthropic', 'claude-opus-5-5',
     {"input_tokens": 120, "cache_read_input_tokens": 9000, "cache_creation_input_tokens": 300, "output_tokens": 45},
     [120, 9000, 300, 0, 45], 4680.0),
    ('anthropic 1h split', 'anthropic', 'claude-opus-5-5',
     {"input_tokens": 100, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 1000, "cache_creation": {"ephemeral_5m_input_tokens": 600, "ephemeral_1h_input_tokens": 400}, "output_tokens": 10},
     [100, 1000, 1000, 400, 10], 7000.0),
    ('anthropic split larger than total', 'anthropic', 'claude-opus-5-5',
     {"input_tokens": 5, "cache_creation_input_tokens": 100, "cache_creation": {"ephemeral_5m_input_tokens": 80, "ephemeral_1h_input_tokens": 70}, "output_tokens": 1},
     [5, 0, 150, 70, 1], 1000.0),
    ('anthropic no cache fields', 'anthropic', 'claude-opus-5-5',
     {"input_tokens": 1000, "output_tokens": 200},
     [1000, 0, 0, 0, 200], 8000.0),
    ('anthropic output only', 'anthropic', 'claude-opus-5-5',
     {"output_tokens": 77},
     [0, 0, 0, 0, 77], 1540.0),
    ('anthropic negative clamps to zero', 'anthropic', 'claude-opus-5-5',
     {"input_tokens": -5, "cache_read_input_tokens": 10, "output_tokens": 3},
     [0, 10, 0, 0, 3], 62.0),
    ('anthropic string numbers', 'anthropic', 'claude-opus-5-5',
     {"input_tokens": "12", "cache_read_input_tokens": "30", "output_tokens": "4"},
     [12, 30, 0, 0, 4], 134.0),
    ('openai with cached prompt tokens', 'openai_chat', 'gpt-4o',
     {"prompt_tokens": 2006, "completion_tokens": 300, "total_tokens": 2306, "prompt_tokens_details": {"cached_tokens": 1920, "audio_tokens": 0}, "completion_tokens_details": {"reasoning_tokens": 0}},
     [86, 1920, 0, 0, 300], 5615.0),
    ('openai without details', 'openai_chat', 'gpt-4o',
     {"prompt_tokens": 50, "completion_tokens": 7},
     [50, 0, 0, 0, 7], 195.0),
    ('openai cached larger than prompt is capped', 'openai_chat', 'gpt-4o',
     {"prompt_tokens": 8, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 99}},
     [0, 8, 0, 0, 2], 30.0),
    ('openai null details', 'openai_chat', 'gpt-4o',
     {"prompt_tokens": 40, "completion_tokens": 5, "prompt_tokens_details": None},
     [40, 0, 0, 0, 5], 150.0),
    ('openai fully cached', 'openai_chat', 'gpt-4o',
     {"prompt_tokens": 1024, "completion_tokens": 1, "prompt_tokens_details": {"cached_tokens": 1024}},
     [0, 1024, 0, 0, 1], 1290.0),
    ('openai reasoning tokens inside completion', 'openai_chat', 'gpt-4o',
     {"prompt_tokens": 100, "completion_tokens": 900, "completion_tokens_details": {"reasoning_tokens": 800}},
     [100, 0, 0, 0, 900], 9250.0),
    ('openai large', 'openai_chat', 'gpt-4o',
     {"prompt_tokens": 1000000, "completion_tokens": 50000, "prompt_tokens_details": {"cached_tokens": 600000}},
     [400000, 600000, 0, 0, 50000], 2250000.0),
    ('empty', 'anthropic', 'claude-opus-5-5',
     {},
     [0, 0, 0, 0, 0], 0.0),
    ('anthropic 5m and 1h split with reads', 'anthropic', 'claude-opus-5-5',
     {"input_tokens": 2048, "cache_read_input_tokens": 50000, "cache_creation_input_tokens": 3000, "cache_creation": {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 2000}, "output_tokens": 640, "service_tier": "standard"},
     [2048, 50000, 3000, 2000, 640], 51992.0),
    ('anthropic 1h split without a total', 'anthropic', 'claude-sonnet-4-5',
     {"input_tokens": 10, "cache_creation": {"ephemeral_1h_input_tokens": 500}, "output_tokens": 3},
     [10, 0, 500, 500, 3], 3075.0),
    ('anthropic zero split with a total', 'anthropic', 'claude-haiku-4-5',
     {"input_tokens": 7, "cache_creation_input_tokens": 400, "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0}, "output_tokens": 9},
     [7, 0, 400, 0, 9], 552.0),
    ('anthropic null fields', 'anthropic', 'claude-opus-5-5',
     {"input_tokens": None, "cache_read_input_tokens": None, "cache_creation_input_tokens": None, "output_tokens": 12},
     [0, 0, 0, 0, 12], 240.0),
    ('anthropic server tool use', 'anthropic', 'claude-sonnet-4-5',
     {"input_tokens": 300, "output_tokens": 50, "server_tool_use": {"web_search_requests": 2}},
     [300, 0, 0, 0, 50], 1650.0),
    ('anthropic split not an object', 'anthropic', 'claude-opus-5-5',
     {"input_tokens": 3, "cache_creation": "nope", "cache_creation_input_tokens": 20, "output_tokens": 1},
     [3, 0, 20, 0, 1], 132.0),
    ('anthropic unknown model', 'anthropic', 'no-such-model',
     {"input_tokens": 1000, "cache_read_input_tokens": 2000, "cache_creation_input_tokens": 300, "output_tokens": 40},
     [1000, 2000, 300, 0, 40], 5325.0),
    ('chat cached with full details', 'openai_chat', 'gpt-4o',
     {"prompt_tokens": 5000, "completion_tokens": 250, "total_tokens": 5250, "prompt_tokens_details": {"cached_tokens": 4864, "audio_tokens": 0}, "completion_tokens_details": {"reasoning_tokens": 128, "audio_tokens": 0, "accepted_prediction_tokens": 0, "rejected_prediction_tokens": 0}},
     [136, 4864, 0, 0, 250], 8920.0),
    ('chat missing completion tokens', 'openai_chat', 'gpt-4o-mini',
     {"prompt_tokens": 80},
     [80, 0, 0, 0, 0], 12.0),
    ('chat empty prompt details', 'openai_chat', 'gpt-4o',
     {"prompt_tokens": 33, "completion_tokens": 4, "prompt_tokens_details": {}},
     [33, 0, 0, 0, 4], 122.5),
    ('chat null cached tokens', 'openai_chat', 'gpt-4o',
     {"prompt_tokens": 64, "completion_tokens": 8, "prompt_tokens_details": {"cached_tokens": None}},
     [64, 0, 0, 0, 8], 240.0),
    ('chat string numbers', 'openai_chat', 'gpt-4o-mini',
     {"prompt_tokens": "1200", "completion_tokens": "40", "prompt_tokens_details": {"cached_tokens": "1024"}},
     [176, 1024, 0, 0, 40], 127.2),
    ('chat unknown model', 'openai_chat', 'no-such-model',
     {"prompt_tokens": 900, "completion_tokens": 90, "prompt_tokens_details": {"cached_tokens": 512}},
     [388, 512, 0, 0, 90], 2667.6),
]


def test_the_binding_gives_exactly_the_rows_and_costs_the_python_twin_gave():
    from context_compiler.llm_usage import cost_of, usage_row
    assert len(TWIN_ROWS) >= 25
    for name, fam, model, usage, row, micros in TWIN_ROWS:
        for f in (fam, ""):
            r = usage_row(model, usage, family=f)
            got = [r["input_tokens"], r["cache_read_tokens"], r["cache_write_tokens"], r["cache_write_1h_tokens"],
                   r["output_tokens"]]
            assert (r["model"], got) == (model, row), (name, f)
        cost = cost_of(model, row[0], row[4], row[1], row[2], row[3])["cost"] * 1e6
        assert abs(cost - micros) < 1e-6, name


def test_usage_row_without_a_family_and_odd_input():
    from context_compiler.llm_usage import usage_row
    assert usage_row(None, {"input_tokens": 3})["model"] == ""
    zero = {"input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "cache_write_1h_tokens": 0,
            "output_tokens": 0}
    assert usage_row("m", {}) == {"model": "m", **zero}
    assert usage_row("m", None) == {"model": "m", **zero}  # not an object: nothing to record
    # an unknown family name is read by shape (the row is still right)
    assert usage_row("m", {"input_tokens": 5}, family="no_such_family") == {**zero, "model": "m", "input_tokens": 5}


def test_the_python_twin_is_gone():
    import context_compiler.llm_usage as lu
    assert not hasattr(lu, "_is_openai_usage")


def test_openai_chat_usage_maps_to_the_four_kinds():
    from context_compiler.llm_usage import usage_row
    r = usage_row("gpt-4o", {"prompt_tokens": 2006, "completion_tokens": 300,
                             "prompt_tokens_details": {"cached_tokens": 1920}})
    assert r == {"model": "gpt-4o", "input_tokens": 86, "cache_read_tokens": 1920, "cache_write_tokens": 0,
                 "cache_write_1h_tokens": 0, "output_tokens": 300}
    # Before: Anthropic keys were read from an OpenAI object, so the row was all zeros.
    assert sum(v for k, v in r.items() if k != "model") > 0


def test_total_input_never_double_counts_the_one_hour_part_or_adds_output():
    from context_compiler.llm_usage import total_input
    assert total_input(100, 1000, 1000) == 2100   # cache_write 1000 already holds its 400 1h tokens
    assert total_input(None, -5, "7") == 7


def test_token_kinds_keep_kinds_and_their_costs_apart():
    from context_compiler.llm_usage import add_token_kinds, cost_of, token_kinds
    k = token_kinds("claude-opus-5-5", 1_000_000, 1_000_000, 1_000_000, 1_000_000, 400_000)
    assert (k["input_tokens"], k["cache_read_tokens"], k["cache_write_tokens"], k["cache_write_1h_tokens"],
            k["output_tokens"], k["total_input_tokens"]) == (1_000_000, 1_000_000, 1_000_000, 400_000, 1_000_000, 3_000_000)
    assert k["cost_input"] == pytest.approx(4.00) and k["cost_cache_read"] == pytest.approx(0.20)
    assert k["cost_cache_write"] == pytest.approx(0.6 * 5.00 + 0.4 * 8.00) and k["cost_output"] == pytest.approx(20.00)
    whole = cost_of("claude-opus-5-5", 1_000_000, 1_000_000, 1_000_000, 1_000_000, 400_000)["cost"]
    assert k["cost_input"] + k["cost_cache_read"] + k["cost_cache_write"] + k["cost_output"] == pytest.approx(whole)
    acc = add_token_kinds(add_token_kinds({}, k), token_kinds("claude-sonnet-5-5", 10, 1))
    assert acc["input_tokens"] == 1_000_010 and acc["output_tokens"] == 1_000_001
    assert token_kinds("m", 0, 0, 0, 5, 9)["cache_write_1h_tokens"] == 5  # 1h part capped at the write total


def test_blended_input_price_is_input_cost_over_input_tokens_per_row_model():
    from context_compiler.llm_usage import blended_input_price, input_spend
    rows = [{"model": "claude-opus-5-5", "input_tokens": 1_000_000},
            {"model": "claude-sonnet-5-5", "cache_read_tokens": 1_000_000, "output_tokens": 9_999_999}]
    usd, tokens = input_spend(rows)
    assert (usd, tokens) == (pytest.approx(4.00 + 0.10), 2_000_000)  # output is never input
    assert blended_input_price(rows) == pytest.approx(4.10 / 2_000_000)
    assert blended_input_price([]) == 0.0 and blended_input_price([None]) == 0.0
