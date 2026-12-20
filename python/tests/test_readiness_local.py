"""Task readiness R2: Local mode, the Rust local checks (crates/cc-rules/src/readiness.rs) through the thin binding,
the proxy's inline call site and the record. No model call: the fake gate and judge fail the test if called."""
from __future__ import annotations

import json
import statistics
import threading
import time

import pytest

import proxy_session as ps
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler._core import readiness_local_checks
from context_compiler.prompt_scoring.config import PromptScoringConfig
from context_compiler.readiness.local import run_checks
from context_compiler.trace import TraceWriter

TOOLS = [{"name": "Read", "description": "Read a file", "input_schema": {"type": "object", "properties": {}}}]
CLOSED = {
    "tool_permission": {"pass", "denied", "unknown"},
    "capability_available": {"pass", "missing", "unapproved", "unknown"},
    "budget_headroom": {"pass", "low", "exhausted", "unknown"},
    "environment": {"pass", "mismatch", "unknown"},
    "instruction_size": {"pass", "empty", "oversized"},
}


def _check(inp):
    return json.loads(readiness_local_checks(json.dumps(inp)))


def test_binding_returns_closed_values_and_verdicts():
    out = _check({"instruction": "add a retry", "tools": ["Read"]})
    assert out["verdict"] == "ready"
    for r in out["results"]:
        if r["check"] == "required_fields":
            assert r["result"] in ("pass", "not_configured") or r["result"].startswith("missing:")
        else:
            assert r["result"] in CLOSED[r["check"]], r
    assert _check({"instruction": " "})["verdict"] == "needs_clarification"
    assert _check({"instruction": "x", "tools": ["Bash"], "denied_tools": ["Bash"]})["verdict"] == "not_authorized"
    assert _check({"instruction": "x", "capabilities": [["db", "missing"]]})["verdict"] == "capability_missing"
    with pytest.raises(ValueError):
        readiness_local_checks("not json")


def test_local_is_an_accepted_mode(tmp_path):
    f = tmp_path / "cc.config.json"
    f.write_text(json.dumps({"prompt_scoring": {"enabled": True, "ask_first": "local"}}), encoding="utf-8")
    assert PromptScoringConfig.load(f).ask_first == "local"


def test_rust_checks_p95_under_a_millisecond():
    ms = []
    for _ in range(500):
        ms.append(run_checks("Add a retry to the upload client, then a test.", {"tools": TOOLS * 20})["latency_ms"])
    ms.sort()
    p50, p95 = statistics.median(ms), ms[int(0.95 * (len(ms) - 1))]
    print(f"\nlocal checks ms p50={p50:.4f} p95={p95:.4f}")
    assert p95 <= 1.0, (p50, p95)


class _NoModel:
    model = "none"

    def p_ambiguous(self, *a, **k):
        raise AssertionError("Local mode must not call the gate")

    def questions(self, *a, **k):
        raise AssertionError("Local mode must not call the judge")


class _Scoring:
    def observe(self, *a, **k):
        pass

    def submit(self, fn):
        threading.Thread(target=fn, daemon=True).start()
        return True


class _Rows:
    def __init__(self):
        self.rows, self.asks = [], []

    def record(self, row):
        self.rows.append(row)
        return 1, "new_task"

    def record_ask_first(self, row):
        self.asks.append(row)


def test_local_mode_records_the_checks_and_calls_no_model(monkeypatch):
    from context_compiler.prompt_scoring.ask_first import AskFirst
    proxy = ps.load_proxy("cc_readiness_r2_local")
    session = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    store = _Rows()
    monkeypatch.setattr(proxy.PROMPT_CFG, "enabled", True)
    monkeypatch.setattr(proxy.PROMPT_CFG, "ask_first", "local")
    monkeypatch.setattr(proxy, "prompt_scoring", _Scoring())
    monkeypatch.setattr(proxy, "prompt_store", store)
    monkeypatch.setattr(proxy, "readiness_store", store)
    monkeypatch.setattr(proxy, "ask_first", AskFirst(proxy.PROMPT_CFG, _NoModel(), _NoModel()))
    try:
        status, _ = session.post({"model": "claude-opus-5-5", "max_tokens": 64, "tools": TOOLS,
                                  "messages": [{"role": "user", "content": "add a retry"}]})
        assert status == 200
        end = time.monotonic() + 5
        while not store.rows and time.monotonic() < end:
            time.sleep(0.01)
    finally:
        session.close()
    assert len(store.rows) == 1 and store.asks == []
    r = store.rows[0]
    assert r["mode"] == "local" and r["status"] == "done" and r["verdict"] == "ready" and r["wait_ms"] == 0
    assert [c["check"] for c in r["local_results"]] == list(CLOSED)[:2] + ["required_fields"] + list(CLOSED)[2:]
    assert r["run_id"] and len(r["instruction_key"]) == 16


@requires_postgres
def test_local_results_are_stored():
    import psycopg
    from psycopg_pool import ConnectionPool
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.readiness.store import ReadinessStore
    out = run_checks("add a retry", {"tools": TOOLS})
    with scratch_dsn("cc_rdy") as dsn:
        PostgresSink(dsn, pool_size=1).close()
        with ConnectionPool(dsn, min_size=1, max_size=1, open=True) as pool:
            assert ReadinessStore(pool).record({
                "workspace_id": "", "instruction_key": "k" * 16, "instruction_version": "v" * 16, "mode": "local",
                "local_results": out["results"], "verdict": out["verdict"], "status": "done"}) == (1, "new_task")
        with psycopg.connect(dsn) as conn:
            got = conn.execute("SELECT local_results, mode FROM cc_readiness").fetchone()
    assert got[1] == "local" and [c["check"] for c in got[0]] == [c["check"] for c in out["results"]]
