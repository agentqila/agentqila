"""The embedded `prompt_score` record on the control plane (plan Task 15): a number and a dimension label keyed by run and
turn, never the prompt. The Rust check refuses any text field and a non-number; an accepted record is stored as the
run's `user` prompt in cc_prompt_usage (a hash of run and turn: no text, no content hash) with its score in
cc_prompt_scores, a scored run stops reading as `no_prompt`, and the prompt-effectiveness endpoint shows the embedded run
under its client. Postgres tests run on a scratch database."""
from __future__ import annotations

import time
import uuid
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

from context_compiler import embedded_core, runtime_api

pytestmark = requires_postgres

WS = "ws_agents"
FACTS = {"org": "org_default", "workspace": WS, "principal": "fin", "chain": ["fin"]}


@pytest.fixture
def pg():
    import psycopg
    from context_compiler import catalog_store as store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_pscore") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, 'org_default', 'Agents') "
                         "ON CONFLICT DO NOTHING", (WS,))
            conn.commit()
        yield dsn, psycopg


def _check(batch):
    out = embedded_core.handle("ingest_check", batch=batch, facts=FACTS)
    assert out.get("ok") is True, out
    return out


def _write(conn, rows, dsn=None):
    """The records route's writes: the rows in the transaction, then (after its commit) the shared score rows through
    the system connection. Returns the refusal codes."""
    from context_compiler.dashboard import server
    b = runtime_api._Batch(conn, SimpleNamespace(workspace=WS, credential_id=None, principal="p_test"), "host1", time.time())
    codes = [b.write(r) for r in rows]
    if dsn and b.prompt_scores:
        conn.commit()
        db = server._DashboardDB(dsn)
        try:
            db.write_embedded_prompt_scores(b.prompt_scores)
        finally:
            db._pool.close()
    return codes


def _score(run, turn, dim, score, **kw):
    return {"kind": "prompt_score", "run_id": run, "ts": 5, "turn_seq": turn, "dimension": dim, "score": score, **kw}


def test_the_check_refuses_text_and_non_numbers():
    bad = [
        _score("r", 1, "cost_cache", 50, text="fix the login bug"),
        _score("r", 1, "cost_cache", 50, prompt="x"),
        _score("r", 1, "cost_cache", 50, findings=["x"]),
        _score("r", 1, "cost_cache", 101),
        _score("r", 1, "cost_cache", "high"),
        _score("r", 1, "clarity", 50),  # a clarity score is an LLM judge's: nothing embedded produces it
        _score("r", 1, "fix the login bug", 5),
        {"kind": "prompt_score", "run_id": "r", "ts": 1, "dimension": "clarity", "score": 5},
    ]
    out = _check(bad)
    assert not out["accepted"] and len(out["refused"]) == len(bad)
    ok = _check([_score("run_1", 2, "cost_cache", 87)])
    assert len(ok["accepted"]) == 1 and ok["accepted"][0]["run_id"] == f"ws:{WS}/run_1"


def test_a_score_is_stored_by_a_hash_of_run_and_turn_with_no_text(pg):
    dsn, psycopg = pg
    rows = _check([{"kind": "run_begin", "run_id": "run_1", "ts": 1, "client": "anthropic"},
                   _score("run_1", 1, "cost_cache", 87), _score("run_1", 1, "compressibility", 60),
                   _score("run_1", 2, "cost_cache", 90)])["accepted"]
    with psycopg.connect(dsn) as conn:
        assert _write(conn, rows, dsn) == [None] * 4
        conn.commit()
        run = runtime_api.run_uuid(WS, f"ws:{WS}/run_1")
        use = conn.execute("SELECT turn_seq, hash, kind FROM cc_prompt_usage WHERE run_id = %s::uuid ORDER BY turn_seq", (run,)).fetchall()
        assert [(t, k) for t, _h, k in use] == [(1, "user"), (2, "user")] and use[0][1] != use[1][1]
        # an embedded prompt's id is not hex: it can never equal a proxy prompt's 16-hex content hash
        assert all(h.startswith("emb_") and len(h) == 16 for _t, h, _k in use)
        assert not any(set(h) <= set("0123456789abcdef") for _t, h, _k in use)
        assert conn.execute("SELECT DISTINCT judge_model FROM cc_prompt_scores").fetchall() == [("rules",)]  # no LLM judged these
        sc = dict(((h, d), s) for h, d, s in conn.execute("SELECT hash, dimension, score FROM cc_prompt_scores").fetchall())
        assert sc[(use[0][1], "cost_cache")] == 87 and sc[(use[0][1], "compressibility")] == 60
        assert conn.execute("SELECT COUNT(*) FROM cc_prompt_versions").fetchone()[0] == 0  # no prompt text, ever
        # a replay changes nothing; a new score for the same dimension replaces the old one
        _write(conn, _check([_score("run_1", 1, "cost_cache", 70)])["accepted"], dsn)
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM cc_prompt_usage WHERE run_id = %s::uuid", (run,)).fetchone()[0] == 2
        assert conn.execute("SELECT score FROM cc_prompt_scores WHERE hash = %s AND dimension = 'cost_cache'", (use[0][1],)).fetchone()[0] == 70


def test_a_scored_run_is_no_longer_no_prompt(pg):
    dsn, psycopg = pg
    with psycopg.connect(dsn) as conn:
        rows = _check([{"kind": "run_begin", "run_id": "run_a", "ts": 1, "client": "anthropic"},
                       {"kind": "run_begin", "run_id": "run_b", "ts": 1, "client": "claude-code"},
                       {"kind": "run_begin", "run_id": "run_c", "ts": 1, "client": "anthropic"},
                       _score("run_a", 1, "cost_cache", 80), _score("run_b", 1, "cost_cache", 80)])["accepted"]
        _write(conn, rows, dsn)
        conn.commit()
        o = {r: conn.execute("SELECT origin, origin_reason FROM cc_runs WHERE run_id = %s::uuid",
                             (runtime_api.run_uuid(WS, f"ws:{WS}/{r}"),)).fetchone() for r in ("run_a", "run_b", "run_c")}
    assert o["run_a"] == ("script", "") and o["run_b"] == ("human", "")
    assert o["run_c"][1] == "no_prompt"  # never scored: still no prompt seen


def test_the_effectiveness_endpoint_shows_the_embedded_run_under_its_client(pg):
    from context_compiler.dashboard import server
    dsn, psycopg = pg
    rows = _check([{"kind": "run_begin", "run_id": "run_e", "ts": 1, "client": "anthropic"},
                   {"kind": "usage", "request_id": "rq1", "ts": 2, "run_id": "run_e", "model": "claude-opus-5-5",
                    "input_tokens": 1000, "output_tokens": 100},
                   _score("run_e", 1, "cost_cache", 80)])["accepted"]
    with psycopg.connect(dsn) as conn:
        for rec in rows:
            if rec["kind"] != "usage":
                _write(conn, [rec], dsn)
        # the usage row, as the ingest writes it (priced by the server); direct here to keep the test local
        run = runtime_api.run_uuid(WS, f"ws:{WS}/run_e")
        conn.execute("""INSERT INTO cc_llm_usage (model, input_tokens, output_tokens, request_id, run_id)
                        VALUES ('claude-opus-5-5', 1000, 100, %s, %s::uuid)""", (str(uuid.uuid4()), run))
        conn.commit()
    db = server._DashboardDB(dsn)
    try:
        d = db.query_prompt_effectiveness(7, 50, None)
    finally:
        db._pool.close()
    c = d["per_client"]["anthropic"]
    assert c["segments"] == 1 and c["median_cost"] > 0
    # the rule dimensions are not the clarity score the relation is about: it says so, never a made-up verdict
    assert c["relation"]["verdict"] == "not enough scored prompts" and c["relation"]["n"] == 0


def test_a_repeated_identical_batch_and_a_huge_turn(pg):
    dsn, psycopg = pg
    rows = _check([_score("run_r", 1, "cost_cache", 80), _score("run_r", 1, "compressibility", 40)])["accepted"]
    big = _check([_score("run_r", 3_000_000_000, "cost_cache", 5)])["accepted"]  # the check allows a count this size
    with psycopg.connect(dsn) as conn:
        assert _write(conn, rows, dsn) == [None, None]
        conn.commit()
        first = [conn.execute(q).fetchone()[0] for q in ("SELECT COUNT(*) FROM cc_prompt_usage", "SELECT COUNT(*) FROM cc_prompt_scores")]
        for _ in range(3):
            assert _write(conn, rows, dsn) == [None, None]
        conn.commit()
        again = [conn.execute(q).fetchone()[0] for q in ("SELECT COUNT(*) FROM cc_prompt_usage", "SELECT COUNT(*) FROM cc_prompt_scores")]
        assert first == again == [1, 2]
        assert _write(conn, big, dsn) == ["invalid_field"]  # above int4: refused by the handler, nothing stored
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM cc_prompt_usage").fetchone()[0] == 1


def test_an_embedded_only_client_with_many_runs_has_an_index_but_no_score_relation(pg):
    from context_compiler.dashboard import server
    dsn, psycopg = pg
    with psycopg.connect(dsn) as conn:
        for i in range(22):
            run_id = f"run_{i}"
            _write(conn, _check([{"kind": "run_begin", "run_id": run_id, "ts": 1, "client": "anthropic"},
                                 _score(run_id, 1, "cost_cache", 50 + i)])["accepted"], dsn)
            run = runtime_api.run_uuid(WS, f"ws:{WS}/{run_id}")
            conn.execute("""INSERT INTO cc_llm_usage (model, input_tokens, output_tokens, request_id, run_id)
                            VALUES ('claude-opus-5-5', %s, 100, %s, %s::uuid)""", (1000 * (i + 1), str(uuid.uuid4()), run))
        conn.commit()
    db = server._DashboardDB(dsn)
    try:
        d = db.query_prompt_effectiveness(7, 50, None)
    finally:
        db._pool.close()
    c = d["per_client"]["anthropic"]
    assert c["segments"] == 22 and c["waste_available"] is True  # the index needs 20 segments, and there are 22
    assert c["relation"]["verdict"] == "not enough scored prompts" and c["relation"]["n"] == 0  # no clarity score embedded
