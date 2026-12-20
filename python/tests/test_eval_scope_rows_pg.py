"""The hierarchy filter on spans and quality signals runs once per run, not once per row (scratch Postgres): same figures as
the per-row predicate, and a Control Tower read over many spans stays fast."""
from __future__ import annotations

import contextlib
import time
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import eval_agentic as ea
from context_compiler import eval_scope

pytestmark = requires_postgres
HIER = {"workspace": "ws_a", "namespaces": ["ns_unassigned"]}
DEFAULT = {"workspace": "ws_default", "namespaces": ["ns_unassigned"]}


@contextlib.contextmanager
def world():
    import psycopg
    from context_compiler import catalog_store, runs
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_rowpred") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            c.execute(runs.RUN_TABLES_SQL)
            catalog_store.ensure_schema(c)
            c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_t', 'T') ON CONFLICT DO NOTHING")
            c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_a','org_t','A'), ('ws_b','org_t','B') ON CONFLICT DO NOTHING")
            yield c


def _runs(c, n_a, n_b, n_none):
    ids = {"a": [], "b": [], "none": []}
    for key, n, ws in (("a", n_a, "ws_a"), ("b", n_b, "ws_b"), ("none", n_none, None)):
        for _ in range(n):
            rid = str(uuid.uuid4())
            c.execute("INSERT INTO cc_runs (run_id, client) VALUES (%s, 'codex')", (rid,))
            if ws:
                c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s, %s)", (rid, ws))
            ids[key].append(rid)
    return ids


def _spans(c, run_ids, per_run, orphans=0):
    rows = []
    for rid in list(run_ids) + [None] * orphans:
        for i in range(per_run):
            sid = str(uuid.uuid4())
            rows.append((sid, rid, None if i % 5 == 0 else (i % 7 != 0), i % 3 + 1, i % 3))
    with c.cursor() as cur:
        cur.executemany("INSERT INTO cc_spans (span_id, agent_id, run_id, kind, start_time, end_time, task_completed, "
                        "tool_calls_total, tool_calls_valid) VALUES (%s, 'ag', %s, 'tool', NOW() - interval '1 hour', NOW(), %s, %s, %s)", rows)


def _per_span_reference(c, hierarchy):
    """The figures as the old per-span predicate computes them."""
    pred, pargs = eval_scope.run_hierarchy_predicate("s.run_id", hierarchy)
    return c.execute("SELECT COUNT(*) FILTER (WHERE s.end_time IS NOT NULL AND s.task_completed IS NOT NULL), "
                     "COUNT(*) FILTER (WHERE s.end_time IS NOT NULL AND s.task_completed IS FALSE), "
                     "COALESCE(SUM(s.tool_calls_total),0), COALESCE(SUM(s.tool_calls_valid),0) "
                     "FROM cc_spans s WHERE s.kind='tool' AND " + pred, pargs).fetchone()


def test_tool_figures_equal_the_per_span_predicate_with_unattributed_and_orphan_spans():
    with world() as c:
        ids = _runs(c, 3, 2, 2)
        _spans(c, ids["a"] + ids["b"] + ids["none"], 6, orphans=7)
        seen = set()
        for h in (HIER, DEFAULT, {"workspace": "ws_b", "namespaces": []}):
            tracked, failed, total, valid = (int(x) for x in _per_span_reference(c, h))
            got = {r["metric"]: r for r in ea.tool_figures(c, 24, h, "")}
            assert got["tool_success"]["n"] == tracked
            assert got["tool_success"]["value"] == (round(1 - failed / tracked, 4) if tracked else None)
            assert got["tool_call_validity"]["n"] == total
            assert got["tool_call_validity"]["value"] == (round(valid / total, 4) if total else None)
            seen.add(tracked)
        assert len(seen) >= 2  # the scopes differ, so the test is not vacuous
        assert ea.tool_figures(c, 24, DEFAULT, "")[0]["n"] > ea.tool_figures(c, 24, HIER, "")[0]["n"]  # none + orphans are default


def test_rework_figure_per_run_signals_equal_the_per_run_scope():
    with world() as c:
        ids = _runs(c, 2, 1, 1)
        for rid in ids["a"] + ids["b"] + ids["none"]:
            c.execute("INSERT INTO cc_quality_signals (window_start, scope, run_id, arm, calls, rework) "
                      "VALUES (date_trunc('hour', NOW()), 'run', %s, 'MAIN', 10, 2)", (rid,))
        c.execute("INSERT INTO cc_quality_signals (window_start, scope, run_id, arm, calls, rework) "
                  "VALUES (date_trunc('hour', NOW()), 'run', 'not-a-uuid', 'MAIN', 10, 0)")
        a = ea.rework_figure(c, 24, HIER, "", "ws_a")
        assert a["n"] == 20 and a["value"] == 0.8
        d = ea.rework_figure(c, 24, DEFAULT, "", "ws_default")
        assert d["n"] == 20  # the unattributed run and the non-uuid row; ws_b's run is not included


def test_control_tower_figures_stay_fast_over_many_spans():
    with world() as c:
        ids = _runs(c, 30, 30, 10)
        _spans(c, ids["a"] + ids["b"] + ids["none"], 300)  # 21,000 spans
        c.execute("ANALYZE")
        t0 = time.monotonic()
        rows = ea.tool_figures(c, 24 * 7, HIER, "")
        ms = (time.monotonic() - t0) * 1000
        assert all(not r["reason"].startswith("could not") for r in rows), rows
        assert ms < 400, ms  # per-span predicate took ~900 ms here; per run ~40 ms
        assert rows[0]["n"] > 0
