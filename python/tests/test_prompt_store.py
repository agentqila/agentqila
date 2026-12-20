import os
import uuid

import pytest

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")  # test-only: never the product database variable
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")


@pytest.fixture
def store():
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.prompt_scoring.store import PromptStore
    sink = PostgresSink(POSTGRES_DSN)  # applies schema.sql
    return PromptStore(sink._pool)


def part(kind, text):
    import json
    from context_compiler._core import prompt_version
    return json.loads(prompt_version(kind, text + uuid.uuid4().hex))


@requires_postgres
def test_usage_versions_and_scores_round_trip(store):
    s = part("system", "sys")
    span = str(uuid.uuid4())
    store.record_usage(span, "conv-1", "agent", {"system": s})
    store.record_usage(span, "conv-1", "agent", {"system": s})  # idempotent
    assert store.scored_hashes([s["hash"]]) == set()
    store.save_scores(s["hash"], [{"dimension": "cost_cache", "score": 90, "findings": []},
                                  {"dimension": "clarity", "score": None, "findings": []}], "m")
    assert store.scored_hashes([s["hash"]]) == {s["hash"]}


@requires_postgres
def test_churn_counts_versions_of_same_kind_in_a_conversation(store):
    conv = uuid.uuid4().hex
    a, b, c = part("domain", "a"), part("domain", "b"), part("system", "c")
    store.record_usage(str(uuid.uuid4()), conv, "agent", {"domain": a, "system": c})
    store.record_usage(str(uuid.uuid4()), conv, "agent", {"domain": b, "system": c})
    assert store.churn(a["hash"]) == 1
    assert store.churn(c["hash"]) == 0


@requires_postgres
def test_record_ask_first(store):
    store.record_ask_first({"span_id": str(uuid.uuid4()), "conversation_id": "c", "user_hash": "h", "mode": "shadow",
                            "p_ambiguous": 0.9, "clarity": 10, "questions": ["which page?"], "action": "would_ask",
                            "latency_ms": 12.0})


def _rows(store, sql, params):
    with store._pool.connection() as conn:
        return conn.execute(sql, params).fetchall()


@requires_postgres
def test_record_usage_idempotent_single_row(store):
    s = part("system", "idem")
    span = str(uuid.uuid4())
    store.record_usage(span, "conv-i", "agent", {"system": s})
    store.record_usage(span, "conv-i", "agent", {"system": s})
    assert _rows(store, "SELECT COUNT(*) FROM cc_prompt_usage WHERE span_id=%s AND hash=%s", (span, s["hash"]))[0][0] == 1
    assert _rows(store, "SELECT COUNT(*) FROM cc_prompt_versions WHERE hash=%s", (s["hash"],))[0][0] == 1


@requires_postgres
def test_record_versions_writes_versions_without_usage(store):
    s = part("system", "nospan")
    store.record_versions("agent", {"system": s})
    store.record_versions("agent", {"system": s})
    assert _rows(store, "SELECT COUNT(*) FROM cc_prompt_versions WHERE hash=%s", (s["hash"],))[0][0] == 1
    assert _rows(store, "SELECT COUNT(*) FROM cc_prompt_usage WHERE hash=%s", (s["hash"],))[0][0] == 0


@requires_postgres
def test_record_ask_first_stored_fields(store):
    span = str(uuid.uuid4())
    store.record_ask_first({"span_id": span, "conversation_id": "c", "user_hash": "h", "mode": "shadow",
                            "p_ambiguous": 0.5, "clarity": 10, "questions": ["which page?"], "action": "would_ask",
                            "latency_ms": 12.0})
    r = _rows(store, """SELECT conversation_id, user_hash, mode, p_ambiguous, clarity, questions, action, latency_ms
                        FROM cc_ask_first_events WHERE span_id=%s""", (span,))
    assert len(r) == 1
    assert r[0] == ("c", "h", "shadow", 0.5, 10, ["which page?"], "would_ask", 12.0)


@requires_postgres
def test_effectiveness_rows_exact(store):
    # a real agent name (the evaluation scope drops the synthetic test-agent- / qa-harness- ids) and scores on the 0-1 scale
    agent = "eff-agent-" + uuid.uuid4().hex
    v, other = part("system", "eff"), part("system", "eff-other")
    used_scores = [0.8, 0.9, 0.7, 0.6, 1.0]   # mean 0.8
    unused_scores = [0.2, 0.4]                # agent spans without usage
    with store._pool.connection() as conn:
        for sc in used_scores + unused_scores:
            span = str(uuid.uuid4())
            conn.execute("INSERT INTO cc_cbe_evaluations (span_id, agent_id, overall_score) VALUES (%s,%s,%s)",
                         (span, agent, sc))
            if sc in used_scores:
                # a second evaluation row of equal score must not change the per-span mean
                conn.execute("INSERT INTO cc_cbe_evaluations (span_id, agent_id, overall_score) VALUES (%s,%s,%s)",
                             (span, agent, sc))
                store.record_usage(span, "c", agent, {"system": v, "domain": part("domain", "d")})
                store.record_usage(span, "c", agent, {"system": v})
            elif sc == 0.2:
                store.record_usage(span, "c", agent, {"system": other})
        conn.commit()
    rows = {r[0]: r for r in store.effectiveness_rows(min_runs=5) if r[0] == v["hash"]}
    assert set(rows) == {v["hash"]}
    _, runs, mean, base = rows[v["hash"]]
    assert runs == 5
    assert mean == pytest.approx(0.8)
    assert base == pytest.approx((sum(used_scores) + sum(unused_scores)) / 7)
    assert all(r[0] != other["hash"] for r in store.effectiveness_rows(min_runs=5))


@requires_postgres
def test_clarity_scored_ignores_null_scores(store):
    s = part("system", "sys")
    store.save_scores(s["hash"], [{"dimension": "cost_cache", "score": 90, "findings": []},
                                  {"dimension": "clarity", "score": None, "findings": []}], "")
    assert store.clarity_scored([s["hash"]]) == set()
    store.save_scores(s["hash"], [{"dimension": "clarity", "score": 70, "findings": []}], "m")
    assert store.clarity_scored([s["hash"]]) == {s["hash"]}
    assert store.clarity_scored([]) == set()
