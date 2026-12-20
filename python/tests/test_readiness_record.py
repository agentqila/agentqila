"""Task readiness R1: the cc_readiness record, linked to its run and instruction version (plan 2026-11-08 B2/B3).

Without Postgres: the instruction identity (Rust extraction + prompt_version) and the proxy's shadow path writing one
row per new human turn. With CC_TEST_POSTGRES_DSN (a scratch database per test): the migration is additive and
idempotent through the normal schema path, version_seq per instruction key, a missing table writes nothing, and the
table is a workspace-scoped RLS table."""
from __future__ import annotations

import json
import threading
import time

import pytest

import proxy_session as ps
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import rls
from context_compiler._core import prompt_extract
from context_compiler.prompt_scoring.ask_first import AskFirst
from context_compiler.readiness.instruction import identity
from context_compiler.trace import TraceWriter

TOOLS = [{"name": "Read", "description": "Read a file", "input_schema": {"type": "object", "properties": {}}}]


def _prompts(messages):
    return json.loads(prompt_extract(json.dumps({"messages": messages}).encode()))


U1 = {"role": "user", "content": "add a retry"}
A1 = {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}
U2 = {"role": "user", "content": "now a test"}


# ── instruction identity ──

def test_edit_of_the_same_turn_keeps_the_key_and_changes_the_version():
    k1, v1 = identity("conv", _prompts([U1]))
    k2, v2 = identity("conv", _prompts([{"role": "user", "content": "add a retry with backoff"}]))
    assert k1 == k2 and v1 != v2


def test_resend_is_the_same_version_and_a_later_turn_is_a_new_key():
    assert identity("conv", _prompts([U1])) == identity("conv", _prompts([U1]))
    k1, _ = identity("conv", _prompts([U1]))
    k2, _ = identity("conv", _prompts([U1, A1, U2]))
    assert k1 != k2
    assert identity("other", _prompts([U1]))[0] != k1  # keyed by conversation


def test_no_identity_without_a_typed_prompt_or_with_an_old_extension():
    assert identity("conv", _prompts([])) is None
    p = _prompts([U1])
    p.pop("user_index")  # a native extension from before R1
    assert identity("conv", p) is None


def test_cc_readiness_is_a_workspace_scoped_rls_table():
    assert rls.TENANCY.get("cc_readiness") == "direct"


# ── the proxy's shadow (Warn async) path ──

class _Gate:
    def p_ambiguous(self, user, prev, timeout=1.0):
        return 0.9


class _Judge:
    model = "fake-judge"

    def questions(self, user, prev, timeout=4.0):
        return {"clarity": 10, "questions": ["Which client?"]}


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


def _shadow_proxy(monkeypatch, name, readiness=True):
    proxy = ps.load_proxy(name)
    session = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    store = _Rows()
    monkeypatch.setattr(proxy.PROMPT_CFG, "enabled", True)
    monkeypatch.setattr(proxy.PROMPT_CFG, "ask_first", "shadow")
    monkeypatch.setattr(proxy, "prompt_scoring", _Scoring())
    monkeypatch.setattr(proxy, "prompt_store", store)
    monkeypatch.setattr(proxy, "readiness_store", store if readiness else None)
    monkeypatch.setattr(proxy, "ask_first", AskFirst(proxy.PROMPT_CFG, _Gate(), _Judge()))
    return proxy, session, store


def _wait(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while not pred() and time.monotonic() < end:
        time.sleep(0.01)
    return pred()


def test_shadow_path_writes_one_readiness_row_per_human_turn(monkeypatch):
    proxy, session, store = _shadow_proxy(monkeypatch, "cc_readiness_r1_shadow")
    try:
        for msgs in ([U1], [U1, A1, U2]):
            status, _ = session.post({"model": "claude-opus-5-5", "max_tokens": 64, "tools": TOOLS, "messages": msgs})
            assert status == 200
        assert _wait(lambda: len(store.rows) == 2), store.rows
    finally:
        session.close()
    a, b = store.rows
    for r in store.rows:
        assert r["mode"] == "warn" and (r["status"], r["agent_acted_before_result"]) in (("done", None), ("late", True)) and r["evaluator_destination"] == "local"
        assert r["verdict"] == "needs_clarification" and r["questions"] == ["Which client?"]
        assert r["evaluator_model"] == "fake-judge" and r["wait_ms"] == 0
        assert r["run_id"] and r["span_id"] and len(r["instruction_key"]) == 16
    assert a["instruction_key"] != b["instruction_key"]
    assert len(store.asks) == 2  # the ask-first event is still written, unchanged


def test_shadow_path_without_a_readiness_store_is_unchanged(monkeypatch):
    proxy, session, store = _shadow_proxy(monkeypatch, "cc_readiness_r1_off", readiness=False)
    try:
        status, _ = session.post({"model": "claude-opus-5-5", "max_tokens": 64, "tools": TOOLS, "messages": [U1]})
        assert status == 200
        assert _wait(lambda: len(store.asks) == 1)
    finally:
        session.close()
    assert store.rows == []


# ── Postgres: migration, version_seq, missing table ──

def _row(key="k" * 16, ver="v" * 16, ws="ws_a", **kw):
    return {"workspace_id": ws, "instruction_key": key, "instruction_version": ver, "mode": "warn",
            "status": "done", "verdict": "ready", **kw}


@requires_postgres
def test_schema_is_additive_and_idempotent():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    with scratch_dsn("cc_rdy") as dsn:
        PostgresSink(dsn, pool_size=1).close()
        PostgresSink(dsn, pool_size=1).close()  # applied again on the next start: no error, nothing duplicated
        with psycopg.connect(dsn) as conn:
            cols = {r[0] for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'cc_readiness'")}
            assert {"workspace_id", "run_id", "turn_seq", "span_id", "instruction_key", "instruction_version",
                    "version_seq", "mode", "trigger", "verdict", "status", "questions", "wait_ms",
                    "agent_acted_before_result", "completed_at"} <= cols
            assert conn.execute("SELECT to_regclass('cc_ask_first_events')").fetchone()[0] is not None


@requires_postgres
def test_version_seq_per_instruction_key():
    from psycopg_pool import ConnectionPool
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.readiness.store import ReadinessStore
    with scratch_dsn("cc_rdy") as dsn:
        PostgresSink(dsn, pool_size=1).close()
        with ConnectionPool(dsn, min_size=1, max_size=2) as pool:
            s = ReadinessStore(pool)
            assert s.record(_row(ver="a" * 16)) == (1, "new_task")
            assert s.record(_row(ver="a" * 16)) == (1, "new_task")  # a resend: same version, same seq
            assert s.record(_row(ver="b" * 16)) == (2, "material_change")  # an edit
            assert s.record(_row(ver="a" * 16)) == (1, "new_task")  # back to the first text
            assert s.record(_row(key="j" * 16, ver="b" * 16)) == (1, "new_task")  # another instruction
            assert s.record(_row(ws="ws_b", ver="b" * 16)) == (1, "new_task")  # another workspace
            with pytest.raises(ValueError):
                s.record(_row(status="bogus"))


@requires_postgres
def test_a_missing_table_records_nothing_and_does_not_raise():
    from psycopg_pool import ConnectionPool
    from context_compiler.readiness.store import ReadinessStore
    with scratch_dsn("cc_rdy") as dsn:  # empty database: schema.sql never applied
        with ConnectionPool(dsn, min_size=1, max_size=1) as pool:
            s = ReadinessStore(pool)
            assert s.record(_row()) is None
            assert s.record(_row()) is None
