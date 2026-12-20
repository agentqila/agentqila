"""One SQL predicate for which cc_cbe_evaluations rows count as real traffic.

Every aggregate over cc_cbe_evaluations (Evaluation / Overview / Quality surfaces, run summaries, drift alerts,
prompt scores) ANDs this in. It excludes test and fixture rows without deleting them:
- agent_id 'test-agent-*' (fixtures; written on a 0-100 scale) and 'qa-harness-*' (the quality A/B harness),
- overall_score above 1 (outside the 0..1 contract),
- rows dated before 2025-01-01 (fixtures with stale clocks).
`left()` rather than LIKE so the text is safe in queries that also take psycopg `%(name)s` parameters.
"""
from __future__ import annotations

REAL_EVAL_SQL = ("(COALESCE(left(agent_id, 11), '') NOT IN ('test-agent-', 'qa-harness-') AND COALESCE(overall_score, 0) <= 1 "
                 "AND timestamp >= TIMESTAMPTZ '2025-01-01')")

# Old rows stored a hallucination score computed against an empty manifest (meaningless). Only rows whose breakdown
# says hallucination.measured = true count in any AVG(hallucination_score); old rows lack the key and drop out of
# that average (and only that one) without being deleted. Use as AVG(hallucination_score) FILTER (WHERE <this>).
HALLUCINATION_MEASURED_SQL = "COALESCE(breakdown->'hallucination'->>'measured', 'false') = 'true'"
AVG_HALLUCINATION_SQL = f"AVG(hallucination_score) FILTER (WHERE {HALLUCINATION_MEASURED_SQL})"


#: A uuid exactly as Postgres prints it (lowercase hex): the only text a uuid column's `::text` can equal.
CANONICAL_UUID_SQL = "'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'"


def _workspace_match(scope: dict):
    """(SQL comparison, argument) for the scope's workspace: `= %s` for one workspace, `= ANY(%s::text[])` for a view
    level's set (`scope["workspaces"]`, a department's or the organization's; view_level D4: never only the first)."""
    if scope.get("workspaces") is not None:
        return "= ANY(%s::text[])", [str(w) for w in scope["workspaces"]]
    return "= %s", scope.get("workspace") or ""


def run_hierarchy_predicate(run_expression: str, scope: dict):
    """SQL and positional arguments for a trusted run column, using catalog ancestry.

    The namespace/workspace of the nearest assigned ancestor wins, matching the
    run-detail permission check. No attribution belongs to Unassigned/default.
    Callers supply the permission-resolved namespaces, never a raw request node.
    """
    from context_compiler.catalog_store import RUN_NAMESPACE_SQL, RUN_WORKSPACE_SQL
    namespace = RUN_NAMESPACE_SQL.replace("%(id)s", run_expression)
    workspace = RUN_WORKSPACE_SQL.replace("%(id)s", run_expression)
    ws_sql, ws_arg = _workspace_match(scope)
    return (f"COALESCE(({namespace}), 'ns_unassigned') = ANY(%s::text[]) AND "
            f"COALESCE(({workspace}), 'ws_default') {ws_sql}",
            [list(scope.get("namespaces") or []), ws_arg])


#: Every run's resolved namespace and workspace in set-based form: one recursive walk up the parent chain of ALL runs at once
#: (at most 8 hops, as RUN_NAMESPACE_SQL / RUN_WORKSPACE_SQL), then the nearest attributed ancestor of each run by one join. The
#: correlated form runs two recursive queries per run (0.8 s for 60,000 runs, repeated by every read of a page); this runs
#: once (about a tenth of that). Placeholders, in order: the permitted namespaces (text[]), the workspace.
_SCOPED_RUNS_SQL = """WITH RECURSIVE up(run_id, anc, parent, depth) AS (
    SELECT run_id, run_id, parent_run_id, 0 FROM cc_runs
    UNION ALL
    SELECT up.run_id, r.run_id, r.parent_run_id, up.depth + 1 FROM up JOIN cc_runs r ON r.run_id = up.parent WHERE up.depth < 8),
  hier_ns AS (SELECT DISTINCT ON (u.run_id) u.run_id, rn.namespace_id FROM up u
              JOIN cc_run_namespaces rn ON rn.run_id = u.anc ORDER BY u.run_id, u.depth),
  hier_ws AS (SELECT DISTINCT ON (u.run_id) u.run_id, rw.workspace_id FROM up u
              JOIN cc_run_workspaces rw ON rw.run_id = u.anc ORDER BY u.run_id, u.depth)
SELECT r.run_id FROM cc_runs r LEFT JOIN hier_ns ON hier_ns.run_id = r.run_id LEFT JOIN hier_ws ON hier_ws.run_id = r.run_id
WHERE COALESCE(hier_ns.namespace_id, 'ns_unassigned') = ANY(%s::text[]) AND COALESCE(hier_ws.workspace_id, 'ws_default') {ws}"""


def row_run_predicate(run_expression: str, scope: dict):
    """The same filter as run_hierarchy_predicate for a column of a LARGE per-row table (spans, signals), but the
    catalog ancestry walk runs once for all runs in cc_runs (a set-based subquery, _SCOPED_RUNS_SQL), not once per row nor
    twice per run. A row whose run is NULL or not in cc_runs gets the answer for a run with no attribution (Unassigned /
    default), computed once. Arguments are the predicate's, twice, in order."""
    ws_sql, ws_arg = _workspace_match(scope)
    run_args = [list(scope.get("namespaces") or []), ws_arg]
    none_pred, none_args = run_hierarchy_predicate("NULL::uuid", scope)
    sql = (f"({run_expression} IN ({_SCOPED_RUNS_SQL.replace('{ws}', ws_sql)}) "
           f"OR (NOT EXISTS (SELECT 1 FROM cc_runs hier_x WHERE hier_x.run_id = {run_expression}) AND {none_pred}))")
    return sql, [*run_args, *none_args]


def trace_hierarchy_predicate(trace_expression: str, scope: dict):
    predicate, args = run_hierarchy_predicate("hierarchy_trace.run_id", scope)
    # packet_id = <ref>::uuid uses cc_telemetry_packet_id_key; `packet_id::text = <ref>` scanned every telemetry row (1.4-1.9 s
    # on 3.5M). Only a canonical lowercase uuid can equal a uuid's text, so any other ref matches nothing, as before, and the
    # guard keeps the cast from ever raising on a non-uuid trace_ref. The expression appears twice: a caller binding it as `%s`
    # passes that argument twice, ahead of the returned args.
    return ("EXISTS (SELECT 1 FROM cc_telemetry hierarchy_trace WHERE "
            f"hierarchy_trace.packet_id = (CASE WHEN ({trace_expression})::text ~ {CANONICAL_UUID_SQL} THEN ({trace_expression})::text::uuid END) "
            f"AND hierarchy_trace.run_id IS NOT NULL AND {predicate})", args)

__all__ = ["REAL_EVAL_SQL", "HALLUCINATION_MEASURED_SQL", "AVG_HALLUCINATION_SQL"]
