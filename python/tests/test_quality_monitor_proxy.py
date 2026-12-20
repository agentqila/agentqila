"""Quality monitoring through the proxy's request path (plan 2026-11-05-quality-monitoring). No real API is called.

Canary: a sticky slice of conversations gets the original request, the rest the feature. Off-switch: a tripped
feature does nothing. Shadow records and never changes bytes. The statistics and the arm are Rust (cc-rules
quality_signals); here the fake upstream proves what is forwarded."""
import json

import pytest

from context_compiler import _core, pipeline_steps


def test_dashboard_comparison_excludes_samples_before_reset(monkeypatch):
    from context_compiler import quality_monitor as qm
    monkeypatch.setattr(qm.time, "time", lambda: 10_000)
    calls = []
    class Connection:
        def execute(self, sql, args):
            calls.append((sql, args))
            return self
        def fetchone(self):
            return ("active", "", {}, None, 5_000, "admin", None)
        def fetchall(self):
            return []
    qm.view(Connection(), "stale_truncate", "on", "ws-a", hours=24, history_path="missing-history")
    assert calls[-1][1] == ["stale_truncate", 5_000, "ws-a"]
from test_proxy_trace import _post, _Upstream, live, proxy  # noqa: F401  (fixtures)
from test_proxy_pipeline_wiring import _rows, _settled
from test_stale_truncate_proxy import COLD, SDK, _convo, _results, _upstream_messages


def _setup(proxy, monkeypatch, mode, pct):
    settings = pipeline_steps.stale_settings({"CC_STALE_TRUNCATE": mode, "CC_STALE_TRUNCATE_MAX_EXTRA_USD": "0"})
    monkeypatch.setenv("CC_CANARY_PCT", str(pct))
    monkeypatch.delenv("CC_QUALITY_MONITOR", raising=False)
    monkeypatch.setattr(proxy, "_QUALITY_GATE", None)
    monkeypatch.setattr(proxy, "STALE", settings)
    monkeypatch.setattr(proxy, "STALE_TRUNCATOR", pipeline_steps.make_stale_truncator())
    monkeypatch.setattr(proxy.CACHE_GUARD, "stale_signal", lambda conv, data, now=None: COLD)


def _variant(i, turns=8):
    c = _convo(turns)
    c["messages"][0]["content"] = f"work through the files, variant {i}"
    return c


def test_canary_skips_the_feature_for_canary_conversations_only(live, monkeypatch):
    proxy, addr, sink, _ = live
    _setup(proxy, monkeypatch, "on", 50)
    arms, n = {}, 12
    for i in range(n):
        p = _variant(i)
        arms[i] = _core.quality_arm("on", "", proxy.RunTracker._conv_key(p["messages"]), 50.0)
        assert _post(addr, p, SDK)[0] == 200
        assert _settled(proxy, i + 1)
        res = _results(_upstream_messages())
        cut = any(r.startswith("[cc:truncated") for r in res)
        assert cut == (arms[i] == "MAIN"), (i, arms[i])
    assert set(arms.values()) == {"MAIN", "CANARY"}, "50% over 12 conversations must hit both arms"
    rows = _rows(sink, "stale_truncate")
    got = [json.loads(r["detail"])["arm"] for r in rows]
    assert got == [arms[i] for i in range(n)]
    for r, i in zip(rows, range(n)):
        assert r["action"] == ("skipped" if arms[i] == "CANARY" else "applied")


def test_arm_is_sticky_across_the_requests_of_a_conversation(live, monkeypatch):
    proxy, addr, sink, _ = live
    _setup(proxy, monkeypatch, "on", 50)
    seen = {}
    for turns in (6, 7, 8, 9):
        assert _post(addr, _variant(3, turns), SDK)[0] == 200
    assert _settled(proxy, 4)
    arms = {json.loads(r["detail"])["arm"] for r in _rows(sink, "stale_truncate")}
    assert len(arms) == 1, arms


def test_shadow_records_the_arm_and_never_changes_bytes(live, monkeypatch):
    proxy, addr, sink, _ = live
    _setup(proxy, monkeypatch, "off", 50)
    assert _post(addr, _variant(1), SDK)[0] == 200
    assert _settled(proxy, 1)
    off_body = _Upstream.bodies[-1]
    _setup(proxy, monkeypatch, "shadow", 50)
    assert _post(addr, _variant(1), SDK)[0] == 200
    assert _settled(proxy, 2)
    assert _Upstream.bodies[-1] == off_body, "shadow must forward exactly what off forwards"
    d = json.loads(_rows(sink, "stale_truncate")[-1]["detail"])
    assert d["arm"] in ("SHADOW", "CANARY") and d["cuts"] > 0 and "quality" in d


def test_off_switch_tripped_feature_does_nothing_and_canary_keeps_recording(live, monkeypatch):
    proxy, addr, sink, _ = live
    _setup(proxy, monkeypatch, "on", 0)
    assert _post(addr, _variant(1), SDK)[0] == 200
    assert _settled(proxy, 1)
    assert any(r.startswith("[cc:truncated") for r in _results(_upstream_messages()))
    gate = proxy._quality_gate()
    assert gate.mon.trip_now("rework_worse", 1.0)
    assert _post(addr, _variant(2), SDK)[0] == 200
    assert _settled(proxy, 2)
    assert not any(r.startswith("[cc:truncated") for r in _results(_upstream_messages()))
    last = _rows(sink, "stale_truncate")[-1]
    assert last["action"] == "skipped" and "tripped" in last["decision"]


def test_unreadable_switch_state_fails_safe_to_off(live, monkeypatch):
    proxy, addr, sink, _ = live
    _setup(proxy, monkeypatch, "on", 0)
    from context_compiler.quality_monitor import QualityGate

    class Boom:
        def __call__(self):
            raise RuntimeError("db down")
    g = QualityGate("on", {}, connect=Boom())
    assert g.known is False and g.effective("MAIN") == "off"
    assert g.refresh_state() is False and g.effective("MAIN") == "off"
    assert QualityGate("on", {}).effective("MAIN") == "on"  # no database: in-memory, known
    assert QualityGate("on", {}).effective("CANARY") == "off"


def test_rework_is_recorded_content_free_on_the_step(live, monkeypatch):
    proxy, addr, sink, _ = live
    _setup(proxy, monkeypatch, "on", 0)
    p = _variant(5, 6)
    assert _post(addr, p, SDK)[0] == 200
    assert _settled(proxy, 1)
    p2 = _variant(5, 6)
    p2["messages"] += [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_new", "name": "Read", "input": {"file_path": "f0.py"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_new", "content": "x", "is_error": True}]}]
    assert _post(addr, p2, SDK)[0] == 200
    assert _settled(proxy, 2)
    q = json.loads(_rows(sink, "stale_truncate")[-1]["detail"])["quality"]
    assert q["calls"] == 1 and q["rework"] == 1 and q["errors"] == 1 and q["refetch"] == 1
    assert "f0.py" not in json.dumps(q)
