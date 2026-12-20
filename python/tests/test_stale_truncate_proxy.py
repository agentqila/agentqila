"""Stale-result truncation through the proxy's request path (CC_STALE_TRUNCATE; plan 2026-11-04-stale-result-truncation).

Off (the default) leaves today's bytes; shadow records what would be cut and changes nothing; on cuts old, large
tool results when the cache is cold and replays the same cuts on later (warm) turns so the new prefix stays
byte-stable. A risk (unknown cache, unpriced model, per-request or monthly cap) is a warning that forwards the
request unchanged (warn) or a 422 stale_truncate_risk (block); shadow never blocks. The decision is Rust's
(cc-rules stale.rs); here the fake upstream proves what is forwarded. No real API is called.
"""
import hashlib
import json

import pytest

from context_compiler import pipeline_steps
from test_proxy_trace import _post, _Upstream, live, proxy  # noqa: F401  (fixtures)
from test_proxy_pipeline_wiring import _rows, _settled, _wait

SDK = {"User-Agent": "anthropic-python/1.2.0"}


def _blob(i, n=6000):
    """Text the compressor leaves alone: one long run of hex words."""
    out, k = [], 0
    while sum(len(x) + 1 for x in out) < n:
        out.append(hashlib.sha256(f"{i}:{k}".encode()).hexdigest()[:12])
        k += 1
    return " ".join(out)


def _convo(turns, last_prompt="what is next"):
    m = [{"role": "user", "content": "work through the files"}]
    for i in range(turns):
        m.append({"role": "assistant", "content": [{"type": "tool_use", "id": f"toolu_{i}", "name": "Read",
                                                    "input": {"file_path": f"f{i}.py"}}]})
        m.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"toolu_{i}",
                                               "content": _blob(i)}]})
    return {"model": "claude-sonnet-4-5", "max_tokens": 64, "system": "You are a careful agent.",
            "tools": [{"name": "Read", "input_schema": {"type": "object"}}], "messages": m}


COLD = {"state": "cold", "cause": "cache expired", "from_piece": None, "prefix_tokens": 2000, "read_price": 0.3,
        "write_price": 3.75, "priced": True}
WARM = {**COLD, "state": "warm", "cause": "hit"}


def _setup(proxy, monkeypatch, mode, on_risk="warn", signal=COLD, month=0.0, max_extra=0.0):
    env = {"CC_STALE_TRUNCATE": mode, "CC_STALE_TRUNCATE_ON_RISK": on_risk,
           "CC_STALE_TRUNCATE_MONTH_EXTRA_USD": str(month), "CC_STALE_TRUNCATE_MAX_EXTRA_USD": str(max_extra)}
    settings = pipeline_steps.stale_settings(env)
    monkeypatch.setenv("CC_CANARY_PCT", "0")  # these tests are about the step; the canary has its own tests
    monkeypatch.setenv("CC_QUALITY_MONITOR", "off")
    monkeypatch.setattr(proxy, "_QUALITY_GATE", None)
    monkeypatch.setattr(proxy, "STALE", settings)
    monkeypatch.setattr(proxy, "STALE_TRUNCATOR", pipeline_steps.make_stale_truncator() if mode != "off" else None)
    box = {"signal": signal}

    def fake(conv, data, now=None):
        if isinstance(box["signal"], Exception):
            raise box["signal"]
        return box["signal"]
    monkeypatch.setattr(proxy.CACHE_GUARD, "stale_signal", fake)
    return box


def _upstream_messages(i=-1):
    return json.loads(_Upstream.bodies[i])["messages"]


def _results(msgs):
    return [b["content"] for m in msgs if isinstance(m["content"], list) for b in m["content"]
            if b.get("type") == "tool_result"]


def test_off_is_the_default_and_leaves_the_bytes(live, monkeypatch):
    proxy, addr, sink, _ = live
    assert pipeline_steps.stale_settings({})["mode"] == "off"
    assert pipeline_steps.stale_settings({"CC_STALE_TRUNCATE": "bogus"})["mode"] == "off"
    _setup(proxy, monkeypatch, "off")
    assert _post(addr, _convo(8), SDK)[0] == 200
    assert _settled(proxy, 1)
    assert _rows(sink, "stale_truncate") == []
    assert all(len(r) > 5000 and not r.startswith("[cc:truncated") for r in _results(_upstream_messages()))


def test_shadow_records_and_changes_nothing(live, monkeypatch):
    proxy, addr, sink, _ = live
    _setup(proxy, monkeypatch, "off")
    assert _post(addr, _convo(8), SDK)[0] == 200
    assert _settled(proxy, 1)
    baseline = _Upstream.bodies[0]
    _setup(proxy, monkeypatch, "shadow", on_risk="block")
    assert _post(addr, _convo(8), SDK)[0] == 200
    assert _settled(proxy, 2)
    assert _Upstream.bodies[1] == baseline, "shadow: the request is byte-identical"
    row = _rows(sink, "stale_truncate")[0]
    d = json.loads(row["detail"])
    assert row["action"] == "passed" and d["mode"] == "shadow" and d["reason"] == "would_cut"
    assert d["cuts"] == 4 and d["bytes_before"] > d["bytes_after"] and d["token_estimate"] == "bytes/4"
    assert "est_saving_usd" in d and "est_extra_usd" in d and "net_usd" in d
    assert "work through the files" not in row["decision"] and "f0.py" not in json.dumps(d)  # no content


def test_on_cuts_old_results_when_cold_and_keeps_recent(live, monkeypatch):
    proxy, addr, sink, _ = live
    _setup(proxy, monkeypatch, "on")
    assert _post(addr, _convo(8), SDK)[0] == 200
    assert _settled(proxy, 1)
    res = _results(_upstream_messages())
    assert len(res) == 8
    cut = [r for r in res if r.startswith("[cc:truncated v1 ")]
    assert len(cut) == 4 and all("tool=Read" in r and "sha256=" in r and "re-run the Read tool" in r for r in cut)
    assert all(len(r) > 5000 for r in res[4:]), "the last four turns are untouched"
    row = _rows(sink, "stale_truncate")[0]
    assert row["action"] == "applied"
    d = json.loads(row["detail"])
    assert d["reason"] == "cut" and d["cuts"] == 4 and d["net_usd"] == pytest.approx(d["est_saving_usd"] - d["est_extra_usd"], abs=1e-5)
    assert len(_Upstream.bodies[0]) < len(json.dumps(_convo(8)).encode()) - 15000


def test_warm_never_cuts_but_a_cut_conversation_replays_the_same_bytes(live, monkeypatch):
    proxy, addr, sink, _ = live
    box = _setup(proxy, monkeypatch, "on")
    # a warm conversation that was never cut: untouched
    box["signal"] = WARM
    assert _post(addr, _convo(8), SDK)[0] == 200
    assert _settled(proxy, 1)
    assert not any(r.startswith("[cc:truncated") for r in _results(_upstream_messages()))
    assert _rows(sink, "stale_truncate")[0]["action"] == "skipped"
    # cold: cut; next turn (warm, one more round, the client resends full originals): same cut bytes
    box["signal"] = COLD
    assert _post(addr, _convo(9), SDK)[0] == 200
    assert _settled(proxy, 2)
    first = _upstream_messages()
    box["signal"] = WARM
    assert _post(addr, _convo(10), SDK)[0] == 200
    assert _settled(proxy, 3)
    second = _upstream_messages()
    n = len(first)
    assert second[:n - 1] == first[:n - 1] or _results(second)[:5] == _results(first)[:5]
    assert _results(second)[:5] == _results(first)[:5], "the cut prefix is byte-stable on later turns"
    assert json.loads(_rows(sink, "stale_truncate")[-1]["detail"])["reason"] == "replay"


def test_unknown_cache_is_a_warning_in_warn_mode_and_a_422_in_block_mode(live, monkeypatch):
    proxy, addr, sink, _ = live
    _setup(proxy, monkeypatch, "on", signal=RuntimeError("engine down"))
    assert _post(addr, _convo(8), SDK)[0] == 200
    assert _settled(proxy, 1)
    assert all(len(r) > 5000 for r in _results(_upstream_messages())), "warn: forwarded unchanged"
    row = _rows(sink, "stale_truncate")[0]
    assert row["action"] == "warned" and json.loads(row["detail"])["risk"] == "cache_unknown"
    _setup(proxy, monkeypatch, "on", on_risk="block", signal=RuntimeError("engine down"))
    status, body = _post(addr, _convo(8), SDK)
    assert status == 422 and len(_Upstream.bodies) == 1, "block: not forwarded"
    assert b"stale_truncate_risk" in body and b"f0.py" not in body and b"sha256" not in body
    assert _wait(lambda: any(r["action"] == "blocked" for r in _rows(sink, "stale_truncate")))


def test_shadow_never_blocks_even_on_risk(live, monkeypatch):
    proxy, addr, sink, _ = live
    _setup(proxy, monkeypatch, "shadow", on_risk="block", signal=RuntimeError("engine down"))
    assert _post(addr, _convo(8), SDK)[0] == 200
    assert _settled(proxy, 1)
    d = json.loads(_rows(sink, "stale_truncate")[0]["detail"])
    assert d["risk"] == "cache_unknown" and d["mode"] == "shadow"


def test_unpriced_model_does_not_cut(live, monkeypatch):
    proxy, addr, sink, _ = live
    _setup(proxy, monkeypatch, "on", signal={**COLD, "priced": False})
    assert _post(addr, _convo(8), SDK)[0] == 200
    assert _settled(proxy, 1)
    assert all(len(r) > 5000 for r in _results(_upstream_messages()))
    assert json.loads(_rows(sink, "stale_truncate")[0]["detail"])["risk"] == "unpriced_model"


def test_per_request_extra_cost_cap(live, monkeypatch):
    proxy, addr, sink, _ = live
    big = {**COLD, "prefix_tokens": 400_000}  # worst case about 1.4 USD rewritten
    _setup(proxy, monkeypatch, "on", signal=big, max_extra=0.05)
    assert _post(addr, _convo(8), SDK)[0] == 200
    assert _settled(proxy, 1)
    assert all(len(r) > 5000 for r in _results(_upstream_messages()))
    d = json.loads(_rows(sink, "stale_truncate")[0]["detail"])
    assert d["risk"] == "extra_cost_cap" and d["est_extra_usd"] > 0.05
    _setup(proxy, monkeypatch, "on", on_risk="block", signal=big, max_extra=0.05)
    assert _post(addr, _convo(8), SDK)[0] == 422


def test_monthly_cap_alerts_at_80_percent_then_turns_new_cuts_off(live, monkeypatch):
    proxy, addr, sink, _ = live
    events = []
    monkeypatch.setattr(proxy, "_emit_guard_events", lambda evs: events.extend(evs or ()))
    # each request: ~2000 cached tokens after the cut -> about 0.0069 USD worst case; cap 0.015
    _setup(proxy, monkeypatch, "on", signal=COLD, month=0.015)
    for n in range(1, 4):
        body = _convo(8)
        body["messages"][0]["content"] = f"conversation {n}"  # a different conversation each time
        assert _post(addr, body, SDK)[0] == 200
        assert _settled(proxy, n)
    kinds = [(e["kind"], e["message"]) for e in events]
    assert [k for k, _ in kinds] == ["stale_truncate_budget", "stale_truncate_budget"]
    assert "80%" in kinds[0][1] and "reached" in kinds[1][1]
    rows = _rows(sink, "stale_truncate")
    assert [r["action"] for r in rows] == ["applied", "applied", "applied"]
    body = _convo(8)
    body["messages"][0]["content"] = "conversation 4"
    assert _post(addr, body, SDK)[0] == 200
    assert _settled(proxy, 4)
    assert all(len(r) > 5000 for r in _results(_upstream_messages()))
    last = _rows(sink, "stale_truncate")[-1]
    assert last["action"] == "skipped" and json.loads(last["detail"])["reason"] == "month_cap_reached"


def test_a_failing_step_forwards_the_original_bytes(live, monkeypatch):
    proxy, addr, sink, _ = live
    _setup(proxy, monkeypatch, "on")

    def boom(*a, **k):
        raise RuntimeError("rust broke")
    monkeypatch.setattr(pipeline_steps, "stale_truncate_step", boom)
    assert _post(addr, _convo(8), SDK)[0] == 200
    assert _settled(proxy, 1)
    assert all(len(r) > 5000 for r in _results(_upstream_messages()))
    row = _rows(sink, "stale_truncate")[0]
    assert row["action"] == "error" and "forwarded unchanged" in row["decision"]


def test_real_engine_signal_expired_cache_is_cold(live, monkeypatch):
    """No monkeypatched signal: two requests of one conversation, the second after the cache TTL."""
    proxy, addr, sink, _ = live
    settings = pipeline_steps.stale_settings({"CC_STALE_TRUNCATE": "on", "CC_STALE_TRUNCATE_MAX_EXTRA_USD": "0"})
    monkeypatch.setenv("CC_CANARY_PCT", "0")
    monkeypatch.setattr(proxy, "_QUALITY_GATE", None)
    monkeypatch.setattr(proxy, "STALE", settings)
    monkeypatch.setattr(proxy, "STALE_TRUNCATOR", pipeline_steps.make_stale_truncator())
    from context_compiler import cache_guard as cache_guard_mod
    monkeypatch.setattr(proxy, "CACHE_GUARD", cache_guard_mod.CacheMissGuard())  # no earlier test conversation
    assert _post(addr, _convo(8), SDK)[0] == 200
    assert _settled(proxy, 1)
    assert _rows(sink, "stale_truncate")[0]["action"] == "skipped"  # first request: assumed warm
    import time
    real = time.time
    import types
    from context_compiler import cache_guard as cache_guard_mod
    # two hours later, on the cache guard's clock (the one judge of warm and cold)
    monkeypatch.setattr(cache_guard_mod, "time", types.SimpleNamespace(time=lambda: real() + 7200))
    assert _post(addr, _convo(9), SDK)[0] == 200
    assert _settled(proxy, 2)
    rows = _rows(sink, "stale_truncate")
    d = json.loads(rows[-1]["detail"])
    assert d["cache"].startswith("cold"), d
    assert rows[-1]["action"] == "applied", rows[-1]


def test_dashboard_documents_the_step():
    from context_compiler import trace
    assert "stale_truncate" in trace.COMPONENT_IDS
    assert trace.STAGE_SWITCHES["stale_truncate"].startswith("off by default")
    assert "cold" in trace.STAGE_NOTES["stale_truncate"] and "never content" in trace.STAGE_NOTES["stale_truncate"]
    assert "stale_truncate" in trace.OFF_WHEN_ABSENT


from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402


@requires_postgres
def test_month_counter_roundtrips_through_the_table(proxy, monkeypatch):
    """The additive cc_stale_truncate_month row: saved after an applied request, loaded after a restart."""
    import contextlib
    import time
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_stale") as dsn:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(SCHEMA_SQL)

            class Pool:
                @contextlib.contextmanager
                def connection(self, timeout=None):
                    yield conn

            class Sink:
                _pool = Pool()
            monkeypatch.setattr(proxy, "pg_sink", Sink())
            trunc = pipeline_steps.make_stale_truncator()
            monkeypatch.setattr(proxy, "STALE_TRUNCATOR", trunc)
            now = time.time()
            trunc.load_month("", time.strftime("%Y-%m", time.gmtime(now)), 0.12, True, False)
            proxy._stale_month_save("", now)
            row = conn.execute("SELECT extra_usd, warned, capped FROM cc_stale_truncate_month").fetchone()
            assert row == (pytest.approx(0.12), True, False)
            fresh = pipeline_steps.make_stale_truncator()  # a restart: memory empty, the row is read back
            monkeypatch.setattr(proxy, "STALE_TRUNCATOR", fresh)
            monkeypatch.setattr(proxy, "_stale_months_loaded", set())
            proxy._stale_month_load("", now)
            assert fresh.month("", now)["used_usd"] == pytest.approx(0.12) and fresh.month("", now)["warned"] is True
