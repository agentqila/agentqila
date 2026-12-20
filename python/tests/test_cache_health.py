"""Cache-miss detection and likely-cause diagnosis from recorded LLM usage."""
from datetime import datetime, timedelta, timezone

from context_compiler.llm_usage import cache_health, miss_cause

T0 = datetime(2026, 10, 9, 12, 0, tzinfo=timezone.utc)


def call(sec, read, write, model="claude-opus-5-5", uncached=2):
    return {"time": T0 + timedelta(seconds=sec), "model": model,
            "cache_read_tokens": read, "cache_write_tokens": write, "input_tokens": uncached}


def test_first_call_is_a_cold_start_not_a_miss():
    assert miss_cause(None, call(0, 0, 300_000), []) == "first call: cache warm-up"


def test_a_hit_has_no_cause():
    assert miss_cause(call(0, 400_000, 500), call(20, 401_000, 600), []) is None


def test_model_switch():
    assert miss_cause(call(0, 400_000, 500), call(20, 0, 400_000, model="claude-sonnet-5-5"), []).startswith("model changed")


def test_cache_expired_after_idle_gap():
    assert miss_cause(call(0, 400_000, 500), call(400, 85_000, 315_000), []).startswith("cache expired")


def test_proxy_restart_between_calls():
    restart = T0 + timedelta(seconds=10)
    assert miss_cause(call(0, 400_000, 500), call(20, 85_000, 315_000), [restart]).startswith("proxy restarted")


def test_first_call_right_after_a_restart_is_the_restarts_miss():
    restart = T0 - timedelta(seconds=30)
    assert miss_cause(None, call(0, 85_000, 315_000), [restart]).startswith("proxy restarted")


def test_history_changed_when_only_the_system_prefix_still_hits():
    assert miss_cause(call(0, 400_000, 500), call(20, 85_000, 315_000), []).startswith("conversation history changed")


def test_system_or_tools_changed_when_nothing_hits():
    assert miss_cause(call(0, 400_000, 500), call(20, 0, 400_000), []).startswith("system prompt or tools changed")


def test_health_flags_repeated_unexplained_misses():
    calls = [call(0, 0, 300_000)] + [call(20 * i, 400_000, 500) for i in range(1, 6)]
    calls += [call(130, 85_000, 315_000), call(150, 400_000, 600), call(170, 85_000, 316_000)]
    h = cache_health(calls, [])
    assert h["misses"] == 2 and h["status"] == "warning"
    assert "conversation history changed" in h["top_cause"]
    assert h["miss_cost"] > 0


def test_every_miss_cause_has_a_recommendation():
    calls = [call(0, 400_000, 500), call(20, 85_000, 315_000), call(400, 0, 400_000),
             call(420, 0, 400_000, model="claude-sonnet-5-5")]
    h = cache_health(calls, [])
    assert {r["cause"] for r in h["recommendations"]} == set(h["causes"])
    assert all(r["advice"] and r["cost"] > 0 for r in h["recommendations"])
    costs = [r["cost"] for r in h["recommendations"]]
    assert costs == sorted(costs, reverse=True)


def test_five_minute_expiry_text_unchanged():
    c = miss_cause(call(0, 400_000, 500), call(400, 85_000, 315_000), [])
    assert c == "cache expired: 7 min idle (cache lasts 5 min)"


def with_1h(c, n):
    return {**c, "cache_write_1h_tokens": n}


def test_twenty_minute_gap_after_one_hour_writes_is_not_expiry():
    prev = with_1h(call(0, 400_000, 500), 500)
    c = miss_cause(prev, call(1200, 85_000, 315_000), [])
    assert c and not c.startswith("cache expired")


def test_ninety_minute_gap_after_one_hour_writes_is_expiry_of_60_min_cache():
    prev = with_1h(call(0, 400_000, 500), 500)
    assert miss_cause(prev, call(5400, 0, 400_000), []) == "cache expired: 90 min idle (cache lasts 60 min)"


def test_health_remembers_earlier_one_hour_writes_and_advice_states_duration():
    # 1h writes early on; later calls write nothing new to the 1h cache.
    calls = [with_1h(call(0, 0, 300_000), 300_000), call(20, 400_000, 0),
             call(1220, 400_000, 0),        # 20 min later: still a hit window, a read
             call(1240 + 5400, 0, 400_000)]  # 90 min idle: expired
    h = cache_health(calls, [])
    assert h["causes"] == {"cache expired": 1}
    adv = h["recommendations"][0]["advice"]
    assert "60 minutes" in adv and "5 minutes" not in adv
    five = cache_health([call(0, 400_000, 500), call(400, 0, 400_000)], [])
    assert "5 minutes" in five["recommendations"][0]["advice"]


def test_health_ok_when_only_cold_start():
    calls = [call(0, 0, 300_000)] + [call(20 * i, 400_000, 500) for i in range(1, 6)]
    assert cache_health(calls, [])["status"] == "ok"
