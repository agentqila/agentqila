"""Agentic quality summary (GET /api/eval/agentic-summary): the figures behind the dashboard's Quality score card.

Every figure says how it was obtained. `basis` is `mechanical` (counted from recorded data, no model involved),
`heuristic` (a recorded signal that approximates the thing) or `judged` (a model scored it). A figure with no data is
`value: null, n: 0` plus a `reason`; nothing is estimated or filled in. Nothing here calls a model: the judged rows
read what the scheduler (`eval_judge_scheduler.py`) already wrote to `cc_eval_scores`.

Sources (all read-only, each under a statement timeout):
- tool success / tool call validity: tool spans in `cc_spans` that recorded an outcome;
- rework: the quality monitor's hourly aggregates (`cc_quality_signals`), recorded while its canary runs;
- cache reads: `cc_runs` token totals;
- prompt clarity: `cc_prompt_scores` (a local clarity judge's score), install-wide, shown only in a local install;
- judged and mechanical eval scores: `cc_eval_scores` rows of sampled production traces (`prod-` runs).
"""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

logger = logging.getLogger("context_compiler.eval_agentic")

TIMEOUT_MS = 3000
JUDGED_AGENT_METRICS = ("plan_adherence", "task_completion", "answer_relevancy")
MECHANICAL_EVAL = ("tool_call_correctness", "step_efficiency", "trajectory_match")

LABELS = {
    "tool_success": "Tool success", "tool_call_validity": "Tool call validity", "no_rework": "No rework loops",
    "cache_read_share": "Cache reads", "prompt_clarity": "Prompt clarity",
    "plan_adherence": "Plan adherence", "task_completion": "Task completion", "answer_relevancy": "Answer relevancy",
    "tool_call_correctness": "Tool call correctness", "step_efficiency": "Step efficiency", "trajectory_match": "Trajectory match",
}
_UUID = "'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'"


def parse_window(raw: str) -> Optional[int]:
    """Hours of a window like `24h`, `7d`, `30d` (1 hour to 90 days), or None when it is not one."""
    m = re.fullmatch(r"(\d{1,3})([hd])", (raw or "7d").strip().lower())
    if not m:
        return None
    hours = int(m.group(1)) * (24 if m.group(2) == "d" else 1)
    return hours if 1 <= hours <= 24 * 90 else None


def row(metric: str, *, value: Optional[float] = None, n: int = 0, basis: str = "mechanical", source: str = "", reason: str = "",
        extra: Optional[dict] = None) -> dict:
    """One figure. A value without observations is never returned: n == 0 means value None and a reason."""
    judged = basis == "judged"
    if not n or value is None:
        value, n = None, 0
        reason = reason or "not measured"
    out = {"metric": metric, "label": LABELS.get(metric, metric), "value": None if value is None else round(float(value), 4),
           "n": int(n), "basis": basis, "judged": judged, "source": source, "reason": "" if value is not None else reason}
    if extra:
        out.update(extra)
    return out


def win(col: str, hours: int, offset: int) -> tuple:
    """SQL and args for the time window `col` in [now - offset - hours, now - offset): offset 0 is the latest window, an offset of
    the same length is the one before it (for 'against the period before')."""
    return (f"{col} >= NOW() - make_interval(hours => %s) AND {col} < NOW() - make_interval(hours => %s)", [hours + offset, offset])


def _run_pred(hierarchy: Optional[dict], col: str, per_row: bool = False):
    """The hierarchy filter on a run column. `per_row` for a large table (spans, signals): the ancestry walk runs once per
    run in cc_runs, not once per row (same result; see eval_scope.row_run_predicate)."""
    if hierarchy is None:
        return "TRUE", []
    from context_compiler import eval_scope
    sql, args = (eval_scope.row_run_predicate if per_row else eval_scope.run_hierarchy_predicate)(col, hierarchy)
    return sql, list(args)


def _query(conn: Any, sql: str, args: list):
    """One read in its own transaction with a statement timeout; (rows, None) or ([], reason)."""
    try:
        with conn.transaction():
            conn.execute(f"SET LOCAL statement_timeout = {int(TIMEOUT_MS)}")
            # the ancestry subqueries make the planner's cost estimate huge, which triggers JIT compilation (~0.8 s on the
            # live ccdb) for a query that runs in ~0.15 s
            conn.execute("SET LOCAL jit = off")
            return conn.execute(sql, args).fetchall(), None
    except Exception as e:
        logger.warning("agentic summary read failed: %s", type(e).__name__)
        return [], "could not be read (" + type(e).__name__ + ")"


def tool_figures(conn: Any, hours: int, hierarchy: Optional[dict], agent: str, offset: int = 0) -> list:
    pred, pargs = _run_pred(hierarchy, "s.run_id", per_row=True)
    wsql, wargs = win("s.start_time", hours, offset)
    sql = ("SELECT COUNT(*) FILTER (WHERE tracked), COUNT(*) FILTER (WHERE tracked AND failed), "
           "COALESCE(SUM(tc_total), 0), COALESCE(SUM(tc_valid), 0) FROM ("
           "SELECT s.run_id, (s.end_time IS NOT NULL AND (s.task_completed IS NOT NULL OR (s.metadata->>'error_tracked' = 'true') IS TRUE)) AS tracked, "
           "(s.task_completed IS FALSE OR COALESCE(cardinality(s.error_patterns), 0) > 0) AS failed, "
           "COALESCE(s.tool_calls_total, 0) AS tc_total, COALESCE(s.tool_calls_valid, 0) AS tc_valid "
           "FROM cc_spans s WHERE s.kind = 'tool' AND " + wsql + " "
           "AND (%s = '' OR s.agent_id = %s) AND " + pred + ") t")
    rows, err = _query(conn, sql, [*wargs, agent, agent, *pargs])
    src = "tool spans in cc_spans that recorded an outcome"
    if err:
        return [row("tool_success", source=src, reason=err), row("tool_call_validity", basis="heuristic", source=src, reason=err)]
    tracked, failed, total, valid = (int(x or 0) for x in rows[0])
    out = [row("tool_success", value=(1 - failed / tracked) if tracked else None, n=tracked, source=src,
               reason="no tool call with a recorded outcome in this window")]
    out.append(row("tool_call_validity", value=(valid / total) if total else None, n=total, basis="heuristic",
                   source="tool_calls_valid / tool_calls_total of spans in cc_spans",
                   reason="no span recorded tool call counts in this window"))
    return out


def rework_figure(conn: Any, hours: int, hierarchy: Optional[dict], agent: str, ws: str, offset: int = 0) -> dict:
    src = "cc_quality_signals (quality monitor aggregates, recorded while its canary runs)"
    if agent:
        return row("no_rework", basis="heuristic", source=src, reason="rework is not recorded per agent")
    wsql, wargs = win("window_start", hours, offset)
    if hierarchy is None:
        sql = ("SELECT COALESCE(SUM(calls), 0), COALESCE(SUM(rework), 0) FROM cc_quality_signals WHERE scope = 'workspace' AND " + wsql)
        args: list = [*wargs]
    else:
        pred, pargs = _run_pred(hierarchy, "(CASE WHEN q.run_id ~ " + _UUID + " THEN q.run_id::uuid END)", per_row=True)
        sql = ("SELECT COALESCE(SUM(q.calls), 0), COALESCE(SUM(q.rework), 0) FROM cc_quality_signals q WHERE q.scope = 'run' "
               "AND " + wsql.replace("window_start", "q.window_start") + " AND " + pred)
        args = [*wargs, *pargs]
    rows, err = _query(conn, sql, args)
    if err:
        return row("no_rework", basis="heuristic", source=src, reason=err)
    calls, rework = (int(x or 0) for x in rows[0])
    return row("no_rework", value=(1 - min(rework, calls) / calls) if calls else None, n=calls, basis="heuristic", source=src,
               reason="the quality monitor recorded no calls in this window")


def cache_figure(conn: Any, hours: int, hierarchy: Optional[dict], agent: str, offset: int = 0) -> dict:
    src = "token totals of cc_runs"
    if agent:
        return row("cache_read_share", source=src, reason="cache reads are not recorded per agent")
    pred, pargs = _run_pred(hierarchy, "r.run_id")
    wsql, wargs = win("r.started_at", hours, offset)
    sql = ("SELECT COALESCE(SUM(r.cache_read_tokens), 0), COALESCE(SUM(r.input_tokens + r.cache_read_tokens + r.cache_write_tokens), 0), "
           "COALESCE(SUM(r.requests), 0) FROM cc_runs r WHERE r.requests > 0 AND " + wsql + " AND " + pred)
    rows, err = _query(conn, sql, [*wargs, *pargs])
    if err:
        return row("cache_read_share", source=src, reason=err)
    read, total, n = (int(x or 0) for x in rows[0])
    return row("cache_read_share", value=(read / total) if total else None, n=n, source=src, reason="no run with requests in this window")


def clarity_figure(conn: Any, hours: int, hierarchy: Optional[dict], agent: str, offset: int = 0) -> dict:
    src = "cc_prompt_scores (the local clarity judge)"
    if hierarchy is not None:
        return row("prompt_clarity", basis="judged", source=src, reason="prompt scores are not recorded per workspace")
    if agent:
        return row("prompt_clarity", basis="judged", source=src, reason="prompt scores are not recorded per agent")
    wsql, wargs = win("scored_at", hours, offset)
    rows, err = _query(conn, "SELECT COUNT(*), AVG(score) FROM cc_prompt_scores WHERE dimension = 'clarity' AND score IS NOT NULL AND " + wsql, wargs)
    if err:
        return row("prompt_clarity", basis="judged", source=src, reason=err)
    n, avg = int(rows[0][0] or 0), rows[0][1]
    return row("prompt_clarity", value=(float(avg) / 100.0) if n and avg is not None else None, n=n, basis="judged", source=src,
               reason="no prompt was clarity-scored in this window (the clarity judge may be paused; see Settings > Evaluation)")


def eval_figures(conn: Any, ws: str, hours: int, hierarchy: Optional[dict], agent: str, mode: str, offset: int = 0) -> list:
    """Judged agent metrics and the mechanical eval metrics, from cc_eval_scores of sampled production traces."""
    from context_compiler.eval_scope import trace_hierarchy_predicate
    wsql, wargs = win("e.created_at", hours, offset)
    sql = ("SELECT e.metric, e.judge_provider, COUNT(*) FILTER (WHERE NOT e.unscored AND e.score IS NOT NULL), "
           "AVG(e.score) FILTER (WHERE NOT e.unscored AND e.score IS NOT NULL), "
           "COUNT(*) FILTER (WHERE e.unscored AND e.unscored_code = 'not_measurable_no_plan') "
           "FROM cc_eval_scores e WHERE e.workspace_id = %s AND e.run_id LIKE 'prod-%%' AND e.trace_ref IS NOT NULL "
           "AND " + wsql + " AND (%s = '' OR e.agent = %s)")
    args: list = [ws, *wargs, agent, agent]
    if hierarchy is not None:
        pred, pargs = trace_hierarchy_predicate("e.trace_ref", hierarchy)
        sql += " AND " + pred
        args += pargs
    rows, err = _query(conn, sql + " GROUP BY e.metric, e.judge_provider", args)
    got: dict = {}
    for metric, provider, n, avg, noplan in rows:
        g = got.setdefault(metric, {"n": 0, "sum": 0.0, "noplan": 0, "judged": False})
        g["n"] += int(n or 0)
        g["sum"] += float(avg or 0) * int(n or 0)
        g["noplan"] += int(noplan or 0)
        g["judged"] = g["judged"] or provider not in ("local", "none", "stub", "")
    out = []
    for metric in JUDGED_AGENT_METRICS:
        g = got.get(metric)
        src = "cc_eval_scores (a sample of stored sessions, judged)"
        if err:
            out.append(row(metric, basis="judged", source=src, reason=err))
            continue
        why = {"off": "evaluation judging is off", "metadata": "judging is in metadata mode: no session content is judged. "
               "Switch to content in Settings > Evaluation to measure this"}.get(mode, "no sampled session was judged in this window")
        if metric == "plan_adherence" and g and g["noplan"] and not g["n"]:
            why = f"{g['noplan']} sampled session(s) had no recorded plan, so this is not measurable (not_measurable_no_plan)"
        value = (g["sum"] / g["n"] / 5.0) if g and g["n"] else None  # rubric scale 1-5 reported as a 0-1 share of the top score
        extra = {"scale": "1-5 rubric score divided by 5"}
        if g and g["noplan"]:
            extra["not_measurable_no_plan"] = g["noplan"]
        out.append(row(metric, value=value, n=g["n"] if g else 0, basis="judged", source=src, reason=why, extra=extra))
    for metric in MECHANICAL_EVAL:
        g = got.get(metric)
        if g and g["n"]:
            out.append(row(metric, value=g["sum"] / g["n"], n=g["n"], source="cc_eval_scores (mechanical check on sampled traces)"))
    return out


def annotate(metrics: list, mode: str) -> Optional[dict]:
    """Group, tone, bar, definition and drill-down of each figure, decided by the Rust core (`cc_analytics::agentic_quality`).
    Each metric dict gains those fields; returns the panel-level part (`banner`, `nothing_measured`, `empty_line`), or None when
    the installed core predates the function (the figures are then returned plain)."""
    try:
        from context_compiler import _core as core
        fn = getattr(core, "agentic_assess", None)
    except Exception:  # noqa: BLE001
        fn = None
    if fn is None:
        return None
    import json
    slim = [{"metric": m["metric"], "value": m["value"], "n": m["n"], "reason": m["reason"]} for m in metrics]
    out = json.loads(fn(json.dumps({"metrics": slim, "mode": mode})))
    for m, f in zip(metrics, out["facts"]):
        m.update({k: f[k] for k in ("group", "tone", "bar_pct", "definition", "produced_by", "drill_to", "drill_note")})
    return {"banner": out["banner"], "nothing_measured": out["nothing_measured"], "empty_line": out["empty_line"]}


def summary(db: Any, ws: str, *, hours: int, hierarchy: Optional[dict], agent: str = "", mode: str = "metadata",
            namespace: str = "", offset: int = 0) -> dict:
    """The response body. `hierarchy` is the permission-resolved scope ({"workspace", "namespaces"}) or None (local install)."""
    sysconn = getattr(db, "_system_connection", None) or db._pool.connection
    with sysconn() as conn:
        metrics = []
        metrics += [cache_figure(conn, hours, hierarchy, agent, offset)]
        metrics += tool_figures(conn, hours, hierarchy, agent, offset)
        metrics += [rework_figure(conn, hours, hierarchy, agent, ws, offset), clarity_figure(conn, hours, hierarchy, agent, offset)]
        metrics += eval_figures(conn, ws, hours, hierarchy, agent, mode, offset)
        try:
            conn.rollback()
        except Exception:
            pass
    panel = annotate(metrics, mode)
    return {"window_hours": hours, "offset_hours": offset, "workspace": ws, "namespace": namespace, "agent": agent, "judging_mode": mode,
            "metrics": metrics, "panel": panel}
