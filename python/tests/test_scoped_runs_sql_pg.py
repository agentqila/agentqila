"""The set-based hierarchy filter (eval_scope.row_run_predicate) answers exactly what the per-run correlated filter
(run_hierarchy_predicate inside a per-run subquery) answered, on a hierarchy with deep chains (past the 8-hop cap), a parent cycle,
attributions at different depths, rows with no run and rows whose run is unknown. Also: missing_run_indexes sees the indexes the
explicit apply step builds."""
from __future__ import annotations

import random
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import eval_scope

pytestmark = requires_postgres


def _old_row_predicate(run_expression, scope):
    run_pred, run_args = eval_scope.run_hierarchy_predicate("hier_r.run_id", scope)
    none_pred, none_args = eval_scope.run_hierarchy_predicate("NULL::uuid", scope)
    sql = (f"({run_expression} IN (SELECT hier_r.run_id FROM cc_runs hier_r WHERE {run_pred}) "
           f"OR (NOT EXISTS (SELECT 1 FROM cc_runs hier_x WHERE hier_x.run_id = {run_expression}) AND {none_pred}))")
    return sql, [*run_args, *none_args]


def test_set_based_filter_matches_the_per_run_filter_on_a_hard_hierarchy():
    import psycopg
    random.seed(11)
    with scratch_dsn("cc_scoped_runs") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        c.execute("CREATE TABLE cc_runs (run_id uuid PRIMARY KEY, parent_run_id uuid)")
        c.execute("CREATE TABLE cc_run_namespaces (run_id uuid PRIMARY KEY, namespace_id text)")
        c.execute("CREATE TABLE cc_run_workspaces (run_id uuid PRIMARY KEY, workspace_id text)")
        c.execute("CREATE TABLE cc_spans (span_id bigserial, run_id uuid)")
        ids = [uuid.uuid4() for _ in range(600)]
        parent = {u: (random.choice(ids[:i]) if i and random.random() < 0.7 else None) for i, u in enumerate(ids)}
        chain = [uuid.uuid4() for _ in range(12)]  # deeper than the 8-hop cap
        parent.update({u: (chain[i - 1] if i else None) for i, u in enumerate(chain)})
        a, b = uuid.uuid4(), uuid.uuid4()  # a parent cycle
        parent.update({a: b, b: a})
        every = ids + chain + [a, b]
        for u in every:
            c.execute("INSERT INTO cc_runs VALUES (%s, %s)", (u, parent.get(u)))
            if random.random() < 0.3:
                c.execute("INSERT INTO cc_run_namespaces VALUES (%s, %s)", (u, random.choice(["ns_a", "ns_b", "ns_unassigned", "ns_c"])))
            if random.random() < 0.3:
                c.execute("INSERT INTO cc_run_workspaces VALUES (%s, %s)", (u, random.choice(["ws_default", "ws_x", "ws_y"])))
            c.execute("INSERT INTO cc_spans (run_id) VALUES (%s)", (u,))
        c.execute("INSERT INTO cc_run_namespaces VALUES (%s, 'ns_a') ON CONFLICT (run_id) DO UPDATE SET namespace_id = 'ns_a'", (chain[2],))
        c.execute("INSERT INTO cc_run_workspaces VALUES (%s, 'ws_x') ON CONFLICT (run_id) DO UPDATE SET workspace_id = 'ws_x'", (chain[3],))
        c.execute("INSERT INTO cc_spans (run_id) VALUES (NULL), (%s)", (uuid.uuid4(),))  # no run, unknown run
        seen = set()
        for scope in ({"namespaces": ["ns_a", "ns_unassigned"], "workspace": "ws_default"}, {"namespaces": ["ns_b"], "workspace": "ws_x"},
                      {"namespaces": [], "workspace": "ws_default"}, {"namespaces": ["ns_a", "ns_b", "ns_c", "ns_unassigned"], "workspace": "ws_y"}):
            old, old_args = _old_row_predicate("s.run_id", scope)
            new, new_args = eval_scope.row_run_predicate("s.run_id", scope)
            want = c.execute(f"SELECT span_id FROM cc_spans s WHERE {old} ORDER BY 1", old_args).fetchall()
            got = c.execute(f"SELECT span_id FROM cc_spans s WHERE {new} ORDER BY 1", new_args).fetchall()
            assert got == want
            seen.add(len(want))
        assert len(seen) > 2  # the scopes really differ: the comparison is not vacuous


def test_missing_run_indexes_lists_what_the_apply_step_builds():
    import psycopg
    from context_compiler import runs
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_idx") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        c.execute(SCHEMA_SQL)
        c.execute(runs.RUN_TABLES_SQL)
        before = runs.missing_run_indexes(c)
        assert "idx_llm_usage_run" in before and "idx_spans_run" in before
        done = runs.apply_run_indexes(dsn)
        core = ("idx_llm_usage_run", "idx_spans_run", "idx_telemetry_run", "idx_trace_steps_run")
        assert all(done[n] == "ok" for n in core), done
        assert not set(core) & set(runs.missing_run_indexes(c))


_OLD_WINDOW_PRE = ("(u.run_id IN (SELECT w.run_id FROM cc_llm_usage w WHERE w.created_at >= %(since)s "
                   "AND w.run_id IS NOT NULL) OR (u.run_id IS NULL AND u.created_at >= %(since)s))")


def test_window_pre_selects_the_rows_the_or_form_selected():
    """spend.WINDOW_PRE (one semi-join) against the original `IN (...) OR (run_id IS NULL AND ...)`: whole conversations with a
    row in the window, plus the unattributed rows inside it (an old unattributed row is out)."""
    import datetime as dt

    import psycopg
    from context_compiler import spend as sp
    now = dt.datetime.now(dt.timezone.utc)
    with scratch_dsn("cc_winpre") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        c.execute("CREATE TABLE cc_llm_usage (id bigserial PRIMARY KEY, run_id uuid, created_at timestamptz)")
        runs = [uuid.uuid4() for _ in range(40)]
        random.seed(5)
        for r in runs:  # a conversation: some rows old, some inside the window, some both
            for _ in range(random.randint(1, 6)):
                c.execute("INSERT INTO cc_llm_usage (run_id, created_at) VALUES (%s, %s)",
                          (r, now - dt.timedelta(hours=random.choice([1, 5, 30, 50, 100, 400]))))
        for h in (2, 10, 40, 100):  # unattributed rows, inside and outside a 24 h window
            c.execute("INSERT INTO cc_llm_usage (run_id, created_at) VALUES (NULL, %s)", (now - dt.timedelta(hours=h),))
        since = now - dt.timedelta(hours=24)
        old = c.execute(f"SELECT id FROM cc_llm_usage u WHERE {_OLD_WINDOW_PRE} ORDER BY 1", {"since": since}).fetchall()
        new = c.execute(f"SELECT id FROM cc_llm_usage u WHERE {sp.WINDOW_PRE} ORDER BY 1", {"since": since}).fetchall()
        assert new == old and 0 < len(new) < c.execute("SELECT count(*) FROM cc_llm_usage").fetchone()[0]
        assert "OR (u.run_id IS NULL" not in sp.WINDOW_PRE  # no IN under an OR: Postgres can plan it as a join
