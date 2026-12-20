"""Prompt-effectiveness API (agent-planning Task 7): per human prompt outcomes, the waste index and the score relation,
per client. Structure only: no key of the response holds prompt text. Postgres tests run on a fresh scratch database."""
from __future__ import annotations

import json
import uuid

import pytest

from _scratch_pg import requires_postgres

pytest.importorskip("fastapi")

from context_compiler.dashboard import server  # noqa: E402
from test_delegation_api import _at, _client, _db, _run, _usage, dsn  # noqa: E402,F401

HONESTY = "The proxy cannot see whether you were satisfied; these are cost and rework signals only."


def _turn(conn, rid, seq, sec, kind="human"):
    span = str(uuid.uuid4())
    conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, turn_seq, kind, name, metadata)
                    VALUES (%s, 'h-test', %s, %s, %s, %s, 'run', 'turn', %s::jsonb)""",
                 (span, _at(sec), _at(sec + 30), rid, seq, json.dumps({"prompt_kind": kind})))
    return span


def _call(conn, rid, seq, sec, inp=1000):
    conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, cache_read_tokens, cache_write_tokens,
                    output_tokens, request_id, run_id, turn_seq, latency_ms) VALUES (%s, 'claude-opus-5-5', %s, 0, 0, 100,
                    %s, %s, %s, 1000)""", (_at(sec), inp, str(uuid.uuid4()), rid, seq))


def _prompt(conn, rid, seq, span, score):
    h = uuid.uuid4().hex[:16]
    conn.execute("INSERT INTO cc_prompt_versions (hash, kind, text) VALUES (%s, 'user', 'TOPSECRET plan the thing')", (h,))
    conn.execute("INSERT INTO cc_prompt_usage (span_id, hash, kind, run_id, turn_seq) VALUES (%s, %s, 'user', %s, %s)",
                 (span, h, rid, seq))
    conn.execute("INSERT INTO cc_prompt_scores (hash, dimension, score) VALUES (%s, 'clarity', %s)", (h, score))


def _world(conn, client="claude-code", turns=22, scored=True):
    """A root with `turns` human prompts 10 minutes apart; a sub-agent spawned inside turn 5."""
    root = _run(conn, client=client, start=0, end=turns * 600 + 100)
    for i in range(1, turns + 1):
        span = _turn(conn, root, i, i * 600)
        for k in range(1 + i % 3):
            _call(conn, root, i, i * 600 + 5 * k, inp=1000 * i)
        if scored:
            _prompt(conn, root, i, span, 20 + 3 * i)
    child = _run(conn, client=client, parent=root, start=5 * 600 + 10, end=5 * 600 + 20, name="explore")
    _usage(conn, child, 5 * 600 + 12, inp=50000)
    return root, child


@requires_postgres
def test_prompt_outcomes_partition_run(dsn):  # M5
    import psycopg
    from context_compiler import spend as sp
    with psycopg.connect(dsn) as conn:
        root, child = _world(conn)
        conn.commit()
        family = sp.spend(conn, sp.FAMILY_PRE, "'f'", {"ids": [root, child]})["f"]
    db = _db(dsn)
    try:
        d = db.query_prompt_effectiveness(7, 200, None)
    finally:
        db._pool.close()
    c = d["per_client"]["claude-code"]
    assert c["segments"] == 22 and c["waste_available"] is True
    assert len(d["worst"]) == 22
    assert sum(w["cost_usd"] for w in d["worst"]) == pytest.approx(family["cost_usd"], abs=1e-6)
    assert sum(w["model_calls"] for w in d["worst"]) == family["requests"]
    spawned = [w for w in d["worst"] if w["subagents"]]
    assert [w["turn_seq"] for w in spawned] == [5]
    assert all(0 <= w["waste_index"] <= 100 for w in d["worst"])
    assert c["relation"]["n"] == 22 and c["relation"]["verdict"] is not None


@requires_postgres
def test_clients_partition(dsn):  # M8
    import psycopg
    with psycopg.connect(dsn) as conn:
        _world(conn, "claude-code")
        _world(conn, "codex", turns=3, scored=False)
        _world(conn, "", turns=2, scored=False)
        conn.commit()
    db = _db(dsn)
    try:
        allc = db.query_prompt_effectiveness(7, 50, None)
        codex = db.query_prompt_effectiveness(7, 50, {"clients": ["codex"]})
        every = db.query_prompt_effectiveness(7, 50, {"clients": ["claude-code", "codex", ""]})
    finally:
        db._pool.close()
    assert set(allc["per_client"]) == {"claude-code", "codex", "(unknown)"}
    assert sum(c["segments"] for c in allc["per_client"].values()) == allc["segments"] == 27
    assert set(codex["per_client"]) == {"codex"} and codex["filtered_by_client"] is True
    assert codex["per_client"]["codex"] == allc["per_client"]["codex"]
    assert every["per_client"] == allc["per_client"]
    # too few segments: no composite, a reason, the components stay
    c = allc["per_client"]["codex"]
    assert c["waste_available"] is False and c["waste_reason"] == "too_few_segments" and c["waste_index_median"] is None
    assert c["relation"]["verdict"] == "not enough scored prompts"
    assert c["median_cost"] > 0


@requires_postgres
def test_honesty_sentence_and_no_prompt_text(dsn):  # M6
    import psycopg
    with psycopg.connect(dsn) as conn:
        _world(conn)
        conn.commit()
    db = _db(dsn)
    try:
        d = db.query_prompt_effectiveness(7, 50, None)
    finally:
        db._pool.close()
    assert d["copy"]["honesty"] == HONESTY
    body = json.dumps(d)
    assert "TOPSECRET" not in body and "plan the thing" not in body
    assert set(d["components"]) >= {"cost_usd", "tool_errors", "rework_suspected"}


@requires_postgres
def test_empty_window_says_so(dsn):
    db = _db(dsn)
    try:
        d = db.query_prompt_effectiveness(7, 50, None)
    finally:
        db._pool.close()
    assert d["segments"] == 0 and d["per_client"] == {} and d["worst"] == []
    assert d["note"] == "no human prompts in this window" and d["copy"]["honesty"] == HONESTY


class FakeDB:
    def __init__(self):
        self.calls = []

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_prompt_effectiveness(self, days, limit, f=None):
        self.calls.append((days, limit, f))
        return {"available": True, "days": days, "limit": limit, "clients": (f or {}).get("clients")}


def test_route_validates_and_passes_the_filter(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    r = c.get("/api/prompt-effectiveness"); assert r.json().get("limit") == 50, r.text
    assert c.get("/api/prompt-effectiveness?days=30&limit=5&clients=codex").json()["clients"] == ["codex"]
    assert c.get("/api/prompt-effectiveness?clients=a%01b").status_code == 422
    for bad in ("days=0", "days=31", "limit=0", "limit=201", "days=x"):
        assert c.get(f"/api/prompt-effectiveness?{bad}").status_code == 422


def test_old_core_is_unavailable_not_an_error(monkeypatch):
    from context_compiler import _core
    monkeypatch.delattr(_core, "prompt_segments", raising=False)
    db = server._DashboardDB.__new__(server._DashboardDB)
    d = db.query_prompt_effectiveness(7, 50, None)
    assert d["available"] is False and d["copy"]["honesty"] == HONESTY


@requires_postgres
def test_the_run_advisor_reads_the_planning_inputs(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        root, _child = _world(conn)
        conn.commit()
    db = _db(dsn)
    try:
        with db._pool.connection() as conn:
            family = db._run_family(conn, root, spend=True)
            planning = db._advisor_planning(conn, family)
        advice = db.query_run_advisor(root)
    finally:
        db._pool.close()
    assert planning["available"] is True and len(planning["plans"]) == 2
    assert planning["plans"][0]["recorded"] is False  # no snapshots: the plan rules give a gap, never a finding
    sig = planning["signals"]
    assert sig["waste_index_known"] is True  # 22 prompts in this run
    assert sig["low_clarity_turns"] == [1, 2, 3, 4, 5, 6]
    assert any(g["rule"] == "plan_churn" and "not recorded" in g["reason"] for g in advice["gaps"])
    assert "TOPSECRET" not in json.dumps(advice) + json.dumps(planning)


from test_workspace_scope import _get, ws_world  # noqa: E402,F401  (the shared-mode world: ws_fin / ws_sup)


@requires_postgres
def test_shared_mode_a_root_in_another_workspace_is_not_counted(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        for rid, n in ((w.fin[0], 2), (w.sup[0], 3)):
            for i in range(1, n + 1):
                _turn(conn, rid, i, i * 600)
                _call(conn, rid, i, i * 600 + 5)
        conn.commit()
    fin = _get(w, "fin", "/api/prompt-effectiveness", w.ws_fin)
    sup = _get(w, "sup", "/api/prompt-effectiveness", w.ws_sup)
    assert fin.status_code == 200 and sup.status_code == 200, (fin.text, sup.text)
    assert fin.json()["segments"] >= 2 and sup.json()["segments"] >= 3  # the world has an unturned usage row too
    for body, other in ((fin.text, w.sup[0]), (sup.text, w.fin[0])):
        assert other not in body
    # a non-member of ws_fin asking for ws_fin gets nothing, never the cached fin answer
    assert _get(w, "sup", "/api/prompt-effectiveness", w.ws_fin).json()["segments"] == 0
