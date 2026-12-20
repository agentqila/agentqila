"""Run-scoped queries can use the run indexes (EXPLAIN with seq scans disabled; live Postgres, read-only).

The fact-table indexes are not in schema.sql (P17): they are built here the same way production builds
them, through runs.apply_run_indexes, before any plan is checked.
"""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
pytestmark = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")


@pytest.fixture(scope="module", autouse=True)
def _schema_and_indexes():
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.runs import apply_run_indexes
    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # schema.sql (tables, run columns, cc_runs indexes)
    out = apply_run_indexes(POSTGRES_DSN)
    assert set(out.values()) == {"ok"}, out
    # Fresh statistics, so plans don't depend on what earlier tests left in the tables.
    import psycopg
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        conn.execute("ANALYZE")


def _walk(plan, key):
    out = []
    if isinstance(plan, dict):
        if key in plan:
            out.append(plan)
        for v in plan.values():
            out += _walk(v, key)
    elif isinstance(plan, list):
        for v in plan:
            out += _walk(v, key)
    return out


def _index_names(plan):
    return {n["Index Name"] for n in _walk(plan, "Index Name")}


def _seq_scanned(plan):
    return {n.get("Relation Name") for n in _walk(plan, "Node Type") if n["Node Type"] == "Seq Scan"}


def _plan(sql, params):
    import psycopg
    with psycopg.connect(POSTGRES_DSN, options="-c default_transaction_read_only=on") as conn:
        conn.execute("SET LOCAL enable_seqscan = off")
        plan = conn.execute("EXPLAIN (FORMAT JSON) " + sql, params).fetchone()[0]
        conn.rollback()
    return plan


def _uses(sql, params):
    return _index_names(_plan(sql, params))


IDS = {"ids": [str(uuid.uuid4())], "turn": None, "limit": 100}
#: The run Context tab queries' parameters (a superset of IDS; psycopg ignores the unused ones).
CONTEXT_PARAMS = {**IDS, "r": IDS["ids"][0], "recent": 5000, "q": str(uuid.uuid4()), "s": str(uuid.uuid4()),
                  "comps": ["dedup", "compiler"]}


@pytest.mark.parametrize("name,table", [
    ("RUN_USAGE_SQL", "cc_llm_usage"),
    ("RUN_FIRST_PER_MODEL_SQL", "cc_llm_usage"),
    ("RUN_STEPS_SQL", "cc_trace_steps"),
    ("RUN_CONTEXT_PIECES_SQL", "cc_telemetry"),
    ("RUN_CONTEXT_FAMILY_SQL", "cc_telemetry"),
    ("RUN_CONTEXT_LATEST_REQUEST_SQL", "cc_telemetry"),
    ("RUN_CONTEXT_REQUEST_SQL", "cc_telemetry"),
    ("RUN_CONTEXT_USAGE_SQL", "cc_llm_usage"),
    ("RUN_CONTEXT_STRATEGIES_SQL", "cc_trace_steps"),
    ("SPAN_CONTEXT_PIECES_SQL", "cc_telemetry"),
])
def test_run_fact_queries_never_seq_scan(name, table):
    """Indexed access only; which index the planner picks depends on the data, so only the scan kind is checked."""
    from context_compiler.dashboard import server
    plan = _plan(getattr(server, name), CONTEXT_PARAMS)
    assert table not in _seq_scanned(plan)
    assert _index_names(plan)


def test_steps_query_reads_by_run_id():
    from context_compiler.dashboard.server import RUN_STEPS_SQL
    assert "run_id = r.id" in RUN_STEPS_SQL and "CROSS JOIN LATERAL" in RUN_STEPS_SQL


@pytest.mark.parametrize("name,expected,params", [
    ("TIMELINE_SPANS_SQL", "idx_spans_run", IDS),
    ("RUN_CLASSIC_SPAN_SQL", "idx_spans_run", {"id": str(uuid.uuid4())}),
    ("TIMELINE_PROMPTS_SQL", "idx_prompt_usage_run", {"id": str(uuid.uuid4()), "limit": 100}),
    ("HEALTH_TOOL_STATS_SQL", "idx_spans_run", {"ids": [str(uuid.uuid4())]}),
    ("HEALTH_SLOWEST_SQL", "idx_spans_run", {"ids": [str(uuid.uuid4())]}),
])
def test_timeline_queries_use_run_indexes(name, expected, params):
    from context_compiler.dashboard import server
    plan = _plan(getattr(server, name), params)
    assert expected in _index_names(plan)
    assert not _seq_scanned(plan) & {"cc_spans", "cc_prompt_usage"}


def _list_params():
    return {"since": datetime.now(timezone.utc) - timedelta(days=7), "client": "", "origin": "", "path": "", "outcome": "", "limit": 100}


def test_run_list_uses_run_indexes():
    from context_compiler.dashboard.server import RUN_LIST_SQL, RUN_SORTS
    names = _uses(RUN_LIST_SQL.format(order=RUN_SORTS["recent"]), _list_params())
    assert "idx_runs_parent" in names


@pytest.mark.parametrize("sort", ["recent", "started", "cost", "misses", "duration", "compression"])
def test_run_list_window_never_seq_scans_cc_runs(sort):
    """The list's ended_at window (and every sort) is served by a cc_runs index, never a seq scan."""
    from context_compiler.dashboard.server import RUN_LIST_SQL, RUN_SORTS
    plan = _plan(RUN_LIST_SQL.format(order=RUN_SORTS[sort]), _list_params())
    assert "cc_runs" not in _seq_scanned(plan)
    assert _index_names(plan) & {"idx_runs_started", "idx_runs_parent", "idx_runs_cost"}


def test_fired_uses_the_component_index():
    from context_compiler.dashboard.server import FIRED_SQL
    names = _uses(FIRED_SQL, {"component": "forward", "actions": ["warned"],
                              "since": datetime.now(timezone.utc) - timedelta(days=1), "limit": 200})
    assert "idx_trace_steps_component" in names


@pytest.mark.parametrize("sql,expected", [
    ("SELECT 1 FROM cc_prompt_usage WHERE run_id = ANY(%(ids)s::uuid[])", "idx_prompt_usage_run"),
    ("SELECT 1 FROM cc_ask_first_events WHERE run_id = ANY(%(ids)s::uuid[])", "idx_ask_first_run"),
    ("SELECT 1 FROM cc_cbe_evaluations WHERE run_id = ANY(%(ids)s::uuid[])", "idx_cbe_eval_run"),
    ("SELECT 1 FROM cc_spans WHERE parent_span_id = (%(ids)s::uuid[])[1]", "idx_spans_parent"),
    ("SELECT 1 FROM cc_llm_usage WHERE span_id = (%(ids)s::uuid[])[1] ORDER BY created_at", "idx_llm_usage_span_time"),
])
def test_other_run_lookups_use_their_indexes(sql, expected):
    assert expected in _uses(sql, IDS)
