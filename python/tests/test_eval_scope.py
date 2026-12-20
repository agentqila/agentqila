"""The shared real-traffic predicate is applied by every cc_cbe_evaluations aggregate."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
from context_compiler.eval_scope import AVG_HALLUCINATION_SQL, REAL_EVAL_SQL  # noqa: E402
from context_compiler.dashboard import series, server  # noqa: E402
from context_compiler.prompt_scoring import store  # noqa: E402


def test_predicate_excludes_fixtures_without_percent_signs():
    assert "test-agent-" in REAL_EVAL_SQL and "<= 1" in REAL_EVAL_SQL and "2025-01-01" in REAL_EVAL_SQL
    assert "%" not in REAL_EVAL_SQL  # safe next to psycopg %(name)s parameters


@pytest.mark.parametrize("sql", [series._EVAL_SQL, series._EVAL_TOTAL_SQL, series._EVAL_DIST_SQL,
                                 series._EVAL_AGENTS_SQL, series.RUNS_BEHIND["evaluation"][0],
                                 server.OVERVIEW_EVAL_SQL])
def test_every_evaluation_query_carries_the_predicate(sql):
    assert REAL_EVAL_SQL in sql


def test_drift_run_summary_and_prompt_score_sources_carry_it():
    import inspect
    for fn in (server.__dict__.get("PostgresSink") or None,):
        pass
    src = inspect.getsource(server) + inspect.getsource(store)
    assert src.count("REAL_EVAL_SQL") >= 6


def test_predicate_filters_rows_in_postgres():
    import os
    dsn = os.environ.get("CC_TEST_POSTGRES_DSN", "")
    if not dsn:
        pytest.skip("no CC_TEST_POSTGRES_DSN configured")
    import psycopg
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            """SELECT COUNT(*) FROM (VALUES
                 ('real-agent', 0.8, TIMESTAMPTZ '2026-01-01'), ('test-agent-1', 0.8, TIMESTAMPTZ '2026-01-01'),
                 ('real-agent', 99.0, TIMESTAMPTZ '2026-01-01'), ('real-agent', 0.8, TIMESTAMPTZ '2023-05-05')
               ) AS t(agent_id, overall_score, timestamp) WHERE """ + REAL_EVAL_SQL).fetchone()
    assert rows[0] == 1


def test_hallucination_average_only_counts_measured_rows():
    import inspect
    from context_compiler.eval_scope import HALLUCINATION_MEASURED_SQL
    assert "%" not in AVG_HALLUCINATION_SQL and HALLUCINATION_MEASURED_SQL in AVG_HALLUCINATION_SQL
    src = inspect.getsource(server)
    assert "AVG(hallucination_score)" not in src  # every average goes through the shared filtered form
    assert "AVG_HALLUCINATION_SQL" in src


def test_old_unmeasured_hallucination_rows_drop_out_in_postgres():
    import os
    dsn = os.environ.get("CC_TEST_POSTGRES_DSN", "")
    if not dsn:
        pytest.skip("no CC_TEST_POSTGRES_DSN configured")
    import psycopg
    with psycopg.connect(dsn) as conn:
        r = conn.execute(
            "SELECT " + AVG_HALLUCINATION_SQL + """ FROM (VALUES
                 (0.0::real, '{}'::jsonb), (0.0, '{"hallucination":{"measured":false}}'::jsonb),
                 (0.8, '{"hallucination":{"measured":true}}'::jsonb), (0.6, '{"hallucination":{"measured":true}}'::jsonb)
               ) AS t(hallucination_score, breakdown)""").fetchone()
    assert abs(r[0] - 0.7) < 1e-6
