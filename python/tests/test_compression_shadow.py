"""The compression shadow recorder through the proxy request path (decision D19, plan 2026-11-05-compression-shadow).

Off (the default) does no work and leaves the bytes; sample/all record content-free counts and still forward the same
bytes; a failing analysis or a spent time budget is counted, never raised into the request. No real API is called."""
import json
import time

import pytest

from context_compiler import compression_shadow as cs
from test_proxy_trace import _post, _Upstream, live, proxy  # noqa: F401  (fixtures)
from test_proxy_pipeline_wiring import _settled

core = pytest.importorskip("context_compiler._core")
if not hasattr(core, "shadow_analyze"):
    pytest.skip("core built before the compression shadow", allow_module_level=True)

SDK = {"User-Agent": "anthropic-python/1.2.0"}
SECRET = "ZEBRA-CANARY-7731"


def _records(n=80):
    return json.dumps([{"id": i, "owner": f"{SECRET}-{i}", "status": "failed" if i % 9 == 0 else "ok"} for i in range(n)], indent=2)


def _convo(prompt=f"which record has status failed for {SECRET}-9"):
    return {"model": "claude-sonnet-4-5", "max_tokens": 64, "system": "You are a careful agent.",
            "messages": [{"role": "user", "content": "look at the data"},
                         {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "x"}}]},
                         {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": _records()}]},
                         {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
                         {"role": "user", "content": prompt}]}


class Rows:
    def __init__(self):
        self.rows = []

    def emit_compression_shadow(self, row):
        self.rows.append(row)


def _arm(proxy, monkeypatch, pg, mode, **env):
    rows = Rows()
    monkeypatch.setattr(pg, "emit_compression_shadow", rows.emit_compression_shadow, raising=False)
    monkeypatch.setenv("CC_COMPRESSION_SHADOW", mode)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(proxy, "_SHADOW", None)
    return rows


def _wait_rows(rows, n=1, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end and len(rows.rows) < n:
        time.sleep(0.02)


def test_off_is_the_default_does_no_work_and_leaves_the_bytes(live, monkeypatch):
    proxy, addr, sink, pg = live
    monkeypatch.delenv("CC_COMPRESSION_SHADOW", raising=False)
    monkeypatch.setattr(proxy, "_SHADOW", None)
    rows = Rows()
    monkeypatch.setattr(pg, "emit_compression_shadow", rows.emit_compression_shadow, raising=False)
    assert _post(addr, _convo(), SDK)[0] == 200
    assert _settled(proxy, 1)
    assert proxy._SHADOW is None, "off: the recorder is never even built"
    assert rows.rows == []


def test_all_records_content_free_counts_and_forwards_identical_bytes(live, monkeypatch):
    proxy, addr, sink, pg = live
    _arm(proxy, monkeypatch, pg, "off")
    assert _post(addr, _convo(), SDK)[0] == 200
    assert _settled(proxy, 1)
    baseline = _Upstream.bodies[0]
    rows = _arm(proxy, monkeypatch, pg, "all")
    assert _post(addr, _convo(), SDK)[0] == 200
    assert _settled(proxy, 2)
    assert _Upstream.bodies[1] == baseline, "the request is byte-identical with the shadow on"
    _wait_rows(rows, 3)
    proxy._SHADOW.drain()
    got = {(r["sub_kind"], r["technique"]): r for r in rows.rows}
    assert ("_all", "_requests") in got
    seen = [r for r in rows.rows if r["technique"] == "_seen"]
    assert seen and seen[0]["blocks"] == 1 and seen[0]["bytes_in"] > 1024
    # measured on what the proxy forwards: its own compression already turned the JSON into TOON, so no saving remains
    assert {"whitespace_minify", "bm25_select"} <= {r["technique"] for r in rows.rows if r["blocks"]}
    flat = json.dumps(rows.rows)
    assert SECRET not in flat and "failed" not in flat and "look at the data" not in flat
    assert all(isinstance(v, (int, float)) or k in ("workspace_id", "sub_kind", "technique", "cache_state", "recall_buckets")
               for r in rows.rows for k, v in r.items())


def test_sample_zero_and_a_bad_mode(live, monkeypatch):
    proxy, addr, sink, pg = live
    rows = _arm(proxy, monkeypatch, pg, "sample", CC_COMPRESSION_SHADOW_SAMPLE_PCT="0")
    assert _post(addr, _convo(), SDK)[0] == 200
    assert _settled(proxy, 1)
    time.sleep(0.2)
    assert rows.rows == []
    rows = _arm(proxy, monkeypatch, pg, "maybe")
    assert _post(addr, _convo(), SDK)[0] == 200
    assert _settled(proxy, 2)
    assert rows.rows == [] and proxy._SHADOW.mode == "off" and proxy._SHADOW.warnings


def test_a_failing_analysis_is_swallowed_counted_and_the_request_is_unchanged(live, monkeypatch):
    proxy, addr, sink, pg = live
    _arm(proxy, monkeypatch, pg, "off")
    assert _post(addr, _convo(), SDK)[0] == 200
    baseline = _Upstream.bodies[0]
    rows = _arm(proxy, monkeypatch, pg, "all")
    rec = proxy._shadow_recorder()

    class Boom:
        def __getattr__(self, name):
            def f(*a, **k):
                if name == "shadow_analyze":
                    raise RuntimeError("boom")
                return getattr(core, name)(*a, **k)
            return f
    monkeypatch.setattr(rec, "_core", Boom())
    assert _post(addr, _convo(), SDK)[0] == 200
    assert _settled(proxy, 2)
    assert _Upstream.bodies[1] == baseline
    rec.drain()
    assert rec.stats["errors"] >= 1 and rows.rows == []


def test_the_worker_counts_a_spent_budget_and_errors_as_rows():
    class FakeCore:
        def shadow_config(self, env):
            return json.dumps({"mode": "all", "sample_pct": 10, "budget_ms": 20, "max_blocks": 50, "min_bytes": 1024})

        def shadow_analyze(self, body, sig, cfg, budget_ms=None):
            return json.dumps({"cells": [], "blocks_seen": 0, "skipped_budget": 3, "skipped_max_blocks": 0, "skipped_large": 0,
                               "skipped_no_query": 0, "errors": {"panic": 1}, "elapsed_ms": 1.0, "cache_state": "cold"})
    rows = Rows()
    rec = cs.ShadowRecorder({}, rows, core=FakeCore(), start_worker=False)
    rec.process(b"{}", "ws1", {}, 7200.0)
    by = {r["technique"]: r for r in rows.rows}
    assert by["_skipped_budget"]["blocks"] == 3 and by["_error_panic"]["blocks"] == 1 and by["_requests"]["cache_state"] == "cold"
    assert all(r["hour"] == 7200 and r["workspace_id"] == "ws1" for r in rows.rows)


def test_a_full_queue_drops_and_counts_and_a_large_body_is_skipped():
    class FakeCore:
        def shadow_config(self, env):
            return json.dumps({"mode": "all"})
    rows = Rows()
    rec = cs.ShadowRecorder({}, rows, core=FakeCore(), start_worker=False)
    assert all(rec.submit(b"{}", "w", {}) for _ in range(cs.QUEUE_MAX))
    assert rec.submit(b"{}", "w", {}) is False and rec.stats["dropped_queue"] == 1
    assert rec.submit(b"x" * (cs.MAX_BODY_BYTES + 1), "w", {}) is False and rec.stats["skipped_size"] == 1


def test_an_older_core_keeps_the_feature_off():
    class Old:
        pass
    rec = cs.ShadowRecorder({"CC_COMPRESSION_SHADOW": "all"}, None, core=Old(), start_worker=False)
    assert rec.mode == "off" and rec.selected("c") is False and rec.submit(b"{}", "w", {}) is False


def test_the_real_core_settings_and_deterministic_selection():
    cfg = json.loads(core.shadow_config({"CC_COMPRESSION_SHADOW": "sample", "CC_COMPRESSION_SHADOW_SAMPLE_PCT": "50"}))
    assert (cfg["mode"], cfg["sample_pct"], cfg["budget_ms"], cfg["max_blocks"]) == ("sample", 50, 20, 50)
    a = [core.shadow_selected(json.dumps(cfg), f"c{i}") for i in range(200)]
    assert a == [core.shadow_selected(json.dumps(cfg), f"c{i}") for i in range(200)]
    assert 60 < sum(a) < 140
