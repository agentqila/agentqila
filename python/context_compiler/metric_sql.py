"""The SQL of each catalogue metric (cc_observe::metric_defs), built from the metric's anchor and dimension.

Rust decides what a figure is (unit, anchor, which dimensions and filters it supports); this module only turns that
definition into a query. One builder per anchor family, never per view:

- root-run family (runs, failed_runs, blocked): `cc_runs` rooted in the window by the ROOT run (root-window predicate,
  `metric_defs.root_window_predicate`), sub-agent runs joined by the root. Never a per-span ancestry subquery.
- usage rows (requests, spend, cache_hit_rate, cache_savings_usd, cache_misses, cache_miss_cost_usd, unattributed_calls,
  unattributed_cost_usd): the flagged `cc_llm_usage` rows of `spend.py`, priced by cc_rules::spend (so a widget prices
  exactly like the Cost view). The two unattributed figures are install-wide: a call with no run has no workspace.
- latency: percentile over `cc_llm_usage.latency_ms`.
- trace steps (tokens_saved, compression_savings_usd, guard_warnings, pipeline_errors): per-request facts of
  `cc_trace_steps`, the same rules as `rollup.facts_sql`.
- the budget ledger (budget_metered): `cc_budget_ledger` of one month.

Scopes: none (local mode: every row), one workspace (shared mode: `RUN_SET_SQL`, parameters scope_workspaces (a list: one
workspace or a level's set) and scope_namespaces) and the org level (`org=True`: `ORG_RUN_SET_SQL`, parameter scope_workspaces, an org admin's
`scope: "org"`; calls with no run belong to the org level, so the totals equal the account Cost totals).

`plan()` returns the SQL with named parameters (`%(since)s`, `%(until)s`, `%(period)s`, the run-set parameters when
scoped, `%(f_<dimension>)s` for each filter); `run()` executes a plan. Both stay free of any view or route."""
from __future__ import annotations

from typing import Any, Optional

from context_compiler import metric_defs as md
from context_compiler import spend as sp
from context_compiler.cost_store import WS_DEFAULT, WS_KEY

SINCE, UNTIL = "%(since)s", "%(until)s"
_TS = "AT TIME ZONE 'UTC'"


class UnsupportedMetric(ValueError):
    """The metric, dimension or filter is not in the Rust catalogue's matrix (the message is safe to show)."""


def _bucket(col: str, dimension: str) -> str:
    fmt = "YYYY-MM-DD" if dimension == "day" else 'YYYY-MM-DD"T"HH24:00"Z"'
    return f"to_char({col} {_TS}, '{fmt}')"


def latency_p95_expr(col: str = "latency_ms") -> str:
    """The latency P95 aggregate (the Overview's Observability tile and the widget share it)."""
    return f"percentile_cont(0.95) WITHIN GROUP (ORDER BY {col})"


def pipeline_errors_expr(request: str = "request_id", action: str = "action") -> str:
    """Distinct traced requests with a failed pipeline stage (the Overview tile and the widget share it)."""
    return f"COUNT(DISTINCT {request}) FILTER (WHERE {action} = 'error')"


def _family(window: Optional[dict] = None) -> str:
    """Every run of the families whose root is in the run set (catalog_store.RUN_SET_SQL, or ORG_RUN_SET_SQL at the
    org level)."""
    return f"(SELECT k.run_id FROM cc_runs k WHERE COALESCE(k.parent_run_id, k.run_id) IN ({_run_set(window)}))"


def _filter_sql(metric: dict, filters: Optional[dict], expr_of) -> tuple:
    """(` AND ...`, parameter names) for the filters the metric supports; an unsupported key raises."""
    out, names = "", []
    for dim, values in (filters or {}).items():
        if not values:
            continue
        if dim not in metric["filters"]:
            raise UnsupportedMetric(f"{metric['key']} cannot be filtered by {dim}")
        out += f" AND {expr_of(dim)} = ANY(%(f_{dim})s::text[])"
        names.append(f"f_{dim}")
    return out, names


def _need(metric: dict, dimension: str, filters: Optional[dict], bd: Optional[str] = None) -> set:
    return {dimension, bd} | {d for d, v in (filters or {}).items() if v}


#: Separator between the two parts of a broken-down key (a control character no id or name carries).
SEP = "\x1f"


def _compose(keyfn, dimension: str, bd: Optional[str]) -> str:
    """The key expression of a dimension, and of a (dimension, breakdown) pair joined by chr(31)."""
    return keyfn(dimension) if not bd else f"{keyfn(dimension)} || chr(31) || {keyfn(bd)}"


def _check(metric: dict, dimension: str) -> None:
    if dimension not in metric["dimensions"]:
        raise UnsupportedMetric(f"{metric['key']} cannot be split by {dimension}")


# --- root-run family ------------------------------------------------------------------------------------------------

_RUN_AGG = {
    "runs": "COUNT(*) FILTER (WHERE r.run_id = rt.run_id)",
    # the Overview's "subagent runs": children started by a tool call (a child with no tool_use_id is a side call)
    "subagent_runs": "COUNT(DISTINCT r.run_id) FILTER (WHERE r.parent_run_id IS NOT NULL AND r.tool_use_id <> '')",
    # a child no tool call started (the Overview's "side calls")
    "side_calls": "COUNT(DISTINCT r.run_id) FILTER (WHERE r.parent_run_id IS NOT NULL AND r.tool_use_id = '')",
    "failed_runs": "COUNT(DISTINCT rt.run_id) FILTER (WHERE r.errors > 0)",
    "blocked": "COALESCE(SUM(r.blocked), 0)",
}
_RUN_JOIN = {
    "workspace": "LEFT JOIN cc_run_workspaces rw ON rw.run_id = rt.run_id",
    "application": "LEFT JOIN cc_run_applications ra ON ra.run_id = rt.run_id",
    "namespace": "LEFT JOIN cc_run_namespaces rn ON rn.run_id = rt.run_id",
}


def _run_key(dim: str) -> str:
    return {"none": "''", "day": _bucket("rt.started_at", "day"), "hour": _bucket("rt.started_at", "hour"),
            "workspace": f"COALESCE(rw.workspace_id, '{WS_DEFAULT}')", "application": "COALESCE(ra.application_id, '')",
            "namespace": "COALESCE(rn.namespace_id, 'ns_unassigned')", "client": "rt.client"}[dim]


def _run_plan(metric: dict, dimension: str, filters, scoped: bool, window: dict, bd=None) -> dict:
    key = metric["key"]
    root = md.root_window_predicate("rt", window["since"], window["until"], key)
    fsql, names = _filter_sql(metric, filters, _run_key)
    joins = " ".join(_RUN_JOIN[d] for d in ("workspace", "application", "namespace") if d in _need(metric, dimension, filters, bd))
    scope = " AND rt.run_id IN (" + _run_set(window) + ")" if scoped else ""
    sql = (f"SELECT {_compose(_run_key, dimension, bd)} AS key, {_RUN_AGG[key]} AS value "
           f"FROM cc_runs rt JOIN cc_runs r ON (r.run_id = rt.run_id OR r.parent_run_id = rt.run_id) {joins} "
           f"WHERE {root}{scope}{fsql} GROUP BY 1")
    return {"sql": sql, "kind": "rows", "names": names}


def _run_set(window: Optional[dict] = None) -> str:
    from context_compiler.catalog_store import ORG_RUN_SET_SQL, RUN_SET_SQL
    return ORG_RUN_SET_SQL if (window or {}).get("org") else RUN_SET_SQL


# --- usage rows -----------------------------------------------------------------------------------------------------

_USAGE_JOIN = {
    "workspace": f"LEFT JOIN cc_run_workspaces rw ON rw.run_id = COALESCE(r.parent_run_id, r.run_id)",
    "application": "LEFT JOIN cc_run_applications ra ON ra.run_id = COALESCE(r.parent_run_id, r.run_id)",
}
#: value of a priced Spend (cc_rules::spend::Spend) per metric
_SPEND_VALUE = {"spend": "cost_usd", "requests": "requests", "unattributed_calls": "requests",
                "cache_savings_usd": "cache_savings", "cache_hit_rate": "cache_hit_rate",
                "cache_misses": "cache_misses", "cache_miss_cost_usd": "miss_cost_usd",
                "unattributed_cost_usd": "cost_usd", "compression_share_of_input": "billed_input",
                "requests_in_runs": "requests", "spend_in_runs": "cost_usd"}
#: The usage figures of calls tied to no run: install-wide (a call with no run has no workspace).
_UNATTRIBUTED = ("unattributed_calls", "unattributed_cost_usd")


def _usage_key(dim: str, row: str = "m") -> str:
    return {"none": "''", "day": _bucket(f"{row}.created_at", "day"), "hour": _bucket(f"{row}.created_at", "hour"),
            "workspace": f"COALESCE(NULLIF({WS_KEY}, ''), 'unattributed')",
            "application": "COALESCE(ra.application_id, 'unassigned')", "agent": "u.agent_id",
            "model": f"{row}.model", "client": "COALESCE(NULLIF(u.harness, ''), 'unknown')"}[dim]


def _usage_joins(metric, dimension, filters, bd=None) -> str:
    need = _need(metric, dimension, filters, bd)
    parts = ["JOIN cc_llm_usage u ON u.id = m.id", "LEFT JOIN cc_runs r ON r.run_id = m.run_id"]
    parts += [_USAGE_JOIN[d] for d in ("workspace", "application") if d in need]
    return " ".join(parts)


def _usage_plan(metric: dict, dimension: str, filters, scoped: bool, window: dict, unpriced: bool, bd=None) -> dict:
    s, u = window["since"], window["until"]
    inwin = f"w.created_at >= {s} AND w.created_at < {u}"
    unscoped = (f"(u.run_id IN (SELECT w.run_id FROM cc_llm_usage w WHERE {inwin} AND w.run_id IS NOT NULL) "
                f"OR (u.run_id IS NULL AND u.created_at >= {s} AND u.created_at < {u}))")
    scoped_pre = (f"u.run_id IN (SELECT w.run_id FROM cc_llm_usage w WHERE {inwin} AND w.run_id IS NOT NULL) "
                  f"AND u.run_id IN {_family(window)}")
    key = metric["key"]
    if key in _UNATTRIBUTED and scoped and not (window.get("org") or window.get("org_wide")):
        return {"kind": "empty", "names": [], "sql": "SELECT NULL::text, 0 WHERE FALSE"}  # install-wide figure: a workspace view shows it to org-wide viewers only
    if key in _UNATTRIBUTED:
        pre = unscoped  # install-wide: the same rows whatever the scope (the Overview's `org_only` part)
    elif scoped and window.get("org"):
        pre = f"({scoped_pre} OR (u.run_id IS NULL AND u.created_at >= {s} AND u.created_at < {u}))"
    else:
        pre = scoped_pre if scoped else unscoped
    fsql, names = _filter_sql(metric, filters, _usage_key)
    post = f"m.created_at >= {s} AND m.created_at < {u} AND {sp.NOT_RELAY}"
    if key in _UNATTRIBUTED:
        post += " AND m.run_id IS NULL"
    elif key in ("compression_share_of_input", "requests_in_runs", "spend_in_runs"):
        post += " AND m.run_id IS NOT NULL"  # the Overview's input is the runs' (the unattributed calls are not in it)
    sql = sp.group_sql(sp.flagged_cte(pre, unpriced=unpriced), _compose(_usage_key, dimension, bd), post + fsql,
                       _usage_joins(metric, dimension, filters, bd), unpriced=unpriced)
    return {"sql": sql, "kind": "spend", "names": names, "field": _SPEND_VALUE[key]}


def _share_plan(metric: dict, filters, scoped: bool, window: dict, unpriced: bool) -> dict:
    """Tokens saved as a share of the input of the window: the steps' saved tokens over (saved + the input tokens the
    priced calls of the runs carried), the Overview's `pct_of_input` as a 0..1 ratio. One total only."""
    num = _steps_plan(md.definition("tokens_saved"), "none", None, scoped, window)
    den = _usage_plan({**md.definition("requests"), "key": "compression_share_of_input"}, "none", None, scoped, window, unpriced)
    meta = {"dimension": "none", "breakdown": None}
    return {"kind": "ratio", "num": {**num, "metric": "tokens_saved", **meta}, "den": {**den, "metric": "requests", **meta},
            "names": [], "sql": num["sql"] + " /* over saved + billed input of the runs: */ " + den["sql"]}


def _safety_plan(filters, scoped: bool, window: dict) -> dict:
    """The Overview's Safety headline: the window's warned requests plus the blocked requests of the runs that started in
    it (`guard_warnings` + `blocked`, each with its own anchor). One total only."""
    parts = [dict(_steps_plan(md.definition("guard_warnings"), "none", None, scoped, window), metric="guard_warnings"),
             dict(_run_plan(md.definition("blocked"), "none", None, scoped, window), metric="blocked")]
    meta = {"dimension": "none", "breakdown": None}
    return {"kind": "sum", "parts": [{**p, **meta} for p in parts], "names": [],
            "sql": " /* plus: */ ".join(p["sql"] for p in parts)}


def _latency_plan(metric: dict, dimension: str, filters, scoped: bool, window: dict, bd=None) -> dict:
    s, u = window["since"], window["until"]
    fsql, names = _filter_sql(metric, filters, lambda d: _usage_key(d, "u"))
    joins = ["LEFT JOIN cc_runs r ON r.run_id = u.run_id"]
    joins += [_USAGE_JOIN[d] for d in ("workspace", "application") if d in _need(metric, dimension, filters, bd)]
    scope = (f" AND (u.run_id IN {_family(window)} OR u.run_id IS NULL)" if window.get("org") else
             f" AND u.run_id IN {_family(window)}") if scoped else ""
    sql = (f"SELECT {_compose(lambda d: _usage_key(d, 'u'), dimension, bd)} AS key, {latency_p95_expr('u.latency_ms')} AS value "
           f"FROM cc_llm_usage u {' '.join(joins)} WHERE u.created_at >= {s} AND u.created_at < {u} "
           f"AND u.latency_ms IS NOT NULL{scope}{fsql} GROUP BY 1")
    return {"sql": sql, "kind": "rows", "names": names}


# --- trace steps ----------------------------------------------------------------------------------------------------

def _steps_value(key: str) -> str:
    return {"tokens_saved": "COALESCE(SUM(x.tok) FILTER (WHERE NOT x.gb), 0)",
            "compression_savings_usd": "COALESCE(SUM(x.usd) FILTER (WHERE NOT x.gb), 0)::float8",
            "guard_warnings": "COUNT(*) FILTER (WHERE x.w)",
            # requests a guard did not stop (the Overview's "sent to a provider")
            "sent_requests": "COUNT(*) FILTER (WHERE NOT x.gb)"}[key]


def _step_key(dim: str) -> str:
    return {"none": "''", "day": _bucket("x.ts", "day"), "hour": _bucket("x.ts", "hour"),
            "workspace": f"COALESCE(rw.workspace_id, '{WS_DEFAULT}')", "application": "COALESCE(ra.application_id, 'unassigned')",
            "agent": "x.agent_id", "namespace": "COALESCE(rn.namespace_id, 'ns_unassigned')"}[dim]


_STEP_JOIN = {
    "workspace": "LEFT JOIN cc_run_workspaces rw ON rw.run_id = COALESCE(r.parent_run_id, r.run_id)",
    "application": "LEFT JOIN cc_run_applications ra ON ra.run_id = COALESCE(r.parent_run_id, r.run_id)",
    "namespace": "LEFT JOIN cc_run_namespaces rn ON rn.run_id = COALESCE(r.parent_run_id, r.run_id)",
}


def _facts_inner(window: dict) -> str:
    from context_compiler.dashboard.rollup import _sql_list
    from context_compiler.runs import GUARD_COMPONENTS, OBSERVE_COMPONENTS
    guard = _sql_list(GUARD_COMPONENTS + ("content_moderation",))
    skip = _sql_list(GUARD_COMPONENTS + OBSERVE_COMPONENTS)
    return (f"(SELECT s.request_id, MIN(s.created_at) AS ts, "
            f"(ARRAY_AGG(s.run_id) FILTER (WHERE s.run_id IS NOT NULL))[1] AS run_id, MAX(s.agent_id) AS agent_id, "
            f"BOOL_OR(s.component IN ({guard}) AND s.action = 'blocked') AS gb, "
            f"BOOL_OR(s.action = 'warned' AND s.component NOT IN ({skip})) AS w, "
            f"COALESCE(MAX((s.detail->>'compression_tokens_saved')::bigint), 0) AS tok, "
            f"MAX((s.detail->>'compression_usd_saved')::float8) AS usd "
            f"FROM cc_trace_steps s WHERE s.created_at >= {window['since']} AND s.created_at < {window['until']} "
            f"GROUP BY s.request_id HAVING BOOL_OR(s.run_id IS NOT NULL)) x")


def _steps_plan(metric: dict, dimension: str, filters, scoped: bool, window: dict, bd=None) -> dict:
    fsql, names = _filter_sql(metric, filters, _step_key)
    need = _need(metric, dimension, filters, bd)
    joins = "LEFT JOIN cc_runs r ON r.run_id = x.run_id " + " ".join(_STEP_JOIN[d] for d in ("workspace", "application", "namespace") if d in need)
    scope = f" AND x.run_id IN {_family(window)}" if scoped else ""
    sql = (f"SELECT {_compose(_step_key, dimension, bd)} AS key, {_steps_value(metric['key'])} AS value FROM {_facts_inner(window)} "
           f"{joins} WHERE TRUE{scope}{fsql} GROUP BY 1")
    return {"sql": sql, "kind": "rows", "names": names}


def _errors_plan(metric: dict, dimension: str, filters, scoped: bool, window: dict, bd=None) -> dict:
    key_of = lambda d: {"none": "''", "day": _bucket("s.created_at", "day"), "hour": _bucket("s.created_at", "hour"),
                        "agent": "s.agent_id"}[d]
    fsql, names = _filter_sql(metric, filters, key_of)
    scope = (f" AND (s.run_id IN {_family(window)} OR s.run_id IS NULL)" if window.get("org") else
             f" AND s.run_id IN {_family(window)}") if scoped else ""
    sql = (f"SELECT {_compose(key_of, dimension, bd)} AS key, {pipeline_errors_expr('s.request_id', 's.action')} AS value "
           f"FROM cc_trace_steps s WHERE s.created_at >= {window['since']} AND s.created_at < {window['until']}"
           f"{scope}{fsql} GROUP BY 1")
    return {"sql": sql, "kind": "rows", "names": names}


def _ledger_plan(metric: dict, dimension: str, filters, scoped: bool, window: dict, bd=None) -> dict:
    key_of = lambda d: "''" if d == "none" else "l.workspace_id"
    fsql, names = _filter_sql(metric, filters, key_of)
    scope = " AND l.workspace_id = ANY(%(scope_workspaces)s::text[])" if scoped else ""  # a list: one workspace or a level's set
    sql = (f"SELECT {_compose(key_of, dimension, bd)} AS key, COALESCE(SUM(l.usd_micros), 0)::float8 / 1000000.0 AS value "
           f"FROM cc_budget_ledger l WHERE l.period = %(period)s{scope}{fsql} GROUP BY 1")
    return {"sql": sql, "kind": "rows", "names": names}


# --- judges: scored rows and the execution log -----------------------------------------------------------------------

#: Judge-scored rows (`cc_eval_scores` with a judge id). The application is the one the execution recorded.
_JSCORE_KEY = lambda dim: {  # noqa: E731
    "none": "''", "day": _bucket("s.created_at", "day"), "hour": _bucket("s.created_at", "hour"), "judge": "s.judge_id",
    "judge_version": "s.judge_version::text", "rule": "COALESCE(s.rule_id, '')", "collection": "COALESCE(s.collection_id, '')",
    "agent": "s.agent", "application": "COALESCE(NULLIF(e.application_id, ''), 'unassigned')", "workspace": "s.workspace_id",
    "client": "COALESCE(NULLIF(s.client, ''), 'unknown')"}[dim]
_JSCORE_VALUE = {
    "judge_score_mean": "AVG(s.score) FILTER (WHERE NOT s.unscored)",
    "judge_runs_scored": "COUNT(*) FILTER (WHERE NOT s.unscored)",
    # a score passes when it met the pass bar recorded with it (the collection member's bar, else the default threshold)
    "judge_pass_rate": "(AVG(CASE WHEN s.pass THEN 1.0 ELSE 0.0 END) FILTER (WHERE s.pass IS NOT NULL))::float8"}
_JEXEC_KEY = lambda dim: {  # noqa: E731
    "none": "''", "day": _bucket("e.created_at", "day"), "hour": _bucket("e.created_at", "hour"), "judge": "e.judge_id",
    "rule": "COALESCE(e.rule_id, '')", "collection": "COALESCE(e.collection_id, '')", "workspace": "e.workspace_id",
    "application": "COALESCE(NULLIF(e.application_id, ''), 'unassigned')", "agent": "e.agent", "model": "COALESCE(NULLIF(e.model_returned, ''), 'unknown')",
    "state": "e.state", "skip_code": "COALESCE(NULLIF(e.skip_code, ''), 'none')"}[dim]
_ATTEMPTED = "('done', 'failed', 'dead', 'unscored')"
_JEXEC_VALUE = {
    "judge_spend_usd": "COALESCE(SUM(e.cost_usd), 0)::float8",
    "judge_executions": "COUNT(*)",
    # scored executions over the executions queued for judging (a duplicate is not a judging attempt)
    "judge_coverage": "(COUNT(*) FILTER (WHERE e.state = 'done'))::float8 / NULLIF(COUNT(*) FILTER (WHERE e.state <> 'skipped_duplicate'), 0)",
    "judge_error_rate": f"(COUNT(*) FILTER (WHERE e.state IN ('failed', 'dead')))::float8 / NULLIF(COUNT(*) FILTER (WHERE e.state IN {_ATTEMPTED}), 0)"}


def _judge_scope(col: str, scoped: bool, window: dict) -> str:
    """Workspace scope of a judge table. A local install keeps `default` in the eval tables where its settings workspace
    is `ws_default` (eval_judging.eval_workspace), so that one pair is the same workspace."""
    if not scoped:
        return ""
    return (f" AND ({col} = ANY(%(scope_workspaces)s::text[])"
            f" OR ({col} = 'default' AND 'ws_default' = ANY(%(scope_workspaces)s::text[])))")


def _judge_score_plan(metric: dict, dimension: str, filters, scoped: bool, window: dict, bd=None) -> dict:
    fsql, names = _filter_sql(metric, filters, _JSCORE_KEY)
    join = "LEFT JOIN cc_judge_executions e ON e.execution_id = s.execution_id" if "application" in _need(metric, dimension, filters, bd) else ""
    value = _JSCORE_VALUE[metric["key"]]
    # a group with no scored row has no mean and no pass rate: it is left out (the page reads "needs data"), never 0
    having = f" HAVING {value} IS NOT NULL" if metric["key"] != "judge_runs_scored" else ""
    sql = (f"SELECT {_compose(_JSCORE_KEY, dimension, bd)} AS key, {value} AS value FROM cc_eval_scores s {join} "
           f"WHERE s.judge_id IS NOT NULL AND s.created_at >= {window['since']} AND s.created_at < {window['until']}"
           f"{_judge_scope('s.workspace_id', scoped, window)}{fsql} GROUP BY 1{having}")
    return {"sql": sql, "kind": "rows", "names": names}


def _judge_exec_plan(metric: dict, dimension: str, filters, scoped: bool, window: dict, bd=None) -> dict:
    fsql, names = _filter_sql(metric, filters, _JEXEC_KEY)
    value = _JEXEC_VALUE[metric["key"]]
    having = " HAVING " + value + " IS NOT NULL" if metric["key"] in ("judge_coverage", "judge_error_rate") else ""
    sql = (f"SELECT {_compose(_JEXEC_KEY, dimension, bd)} AS key, {value} AS value FROM cc_judge_executions e "
           f"WHERE e.created_at >= {window['since']} AND e.created_at < {window['until']}{_judge_scope('e.workspace_id', scoped, window)}{fsql} GROUP BY 1{having}")
    return {"sql": sql, "kind": "rows", "names": names}


def _kappa_plan(metric: dict, dimension: str, filters, scoped: bool, window: dict) -> dict:
    """Label rows of the window with the judge they belong to; `run` turns them into kappa per judge (Rust's calibration,
    which needs at least 30 labels: fewer labels give no row, the page reads `needs data`)."""
    fsql, names = _filter_sql(metric, filters, lambda d: {"judge": "j.judge_id", "judge_version": "l.rubric_version::text"}[d])
    sql = (f"SELECT j.judge_id, l.rubric_version, l.judge_model, l.kind, l.judge_label, l.human_label FROM cc_eval_labels l "
           f"JOIN cc_judges j ON j.slug = l.metric WHERE l.created_at >= {window['since']} AND l.created_at < {window['until']}"
           f"{_judge_scope('l.workspace_id', scoped, window)}{fsql}")
    return {"sql": sql, "kind": "kappa", "names": names}


# --- public ---------------------------------------------------------------------------------------------------------

def plan(metric: str, dimension: str = "none", filters: Optional[dict] = None, scoped: bool = False,
         window: Optional[dict] = None, unpriced: bool = False, breakdown: Optional[str] = None,
         org: bool = False, org_wide: bool = False) -> dict:
    """{sql, kind: "rows" | "spend" | "ratio" | "empty", names: [filter parameters], field?} of one metric split by
    `dimension`. `scoped` narrows to the workspace run set (the run-set parameters scope_workspace / scope_namespaces
    must be passed); `org` (with `scoped`) is the org level: the run set of every workspace in scope_workspaces, calls
    with no run included. `org_wide`: the caller may see the whole organization, so a workspace view also shows the
    install-wide unattributed figures (otherwise those answer nothing, as the Overview leaves the part out).
    UnsupportedMetric for a metric, dimension or filter the Rust matrix does not offer."""
    m = md.definition_or_none(metric)
    if m is None:
        raise UnsupportedMetric(f"unknown metric {metric}")
    dimension = dimension or "none"
    _check(m, dimension)
    if breakdown:
        _check(m, breakdown)
    else:
        breakdown = None
    w = {"since": SINCE, "until": UNTIL, **(window or {}), "org": bool(org and scoped), "org_wide": bool(org_wide)}
    key = m["key"]
    if key == "compression_share_of_input":
        _filter_sql(m, filters, lambda d: d)  # the share takes no filter: a non-empty one raises
        p = _share_plan(m, filters, scoped, w, unpriced)
    elif key == "safety_events":
        _filter_sql(m, filters, lambda d: d)
        p = _safety_plan(filters, scoped, w)
    elif key == "judge_agreement_kappa":
        p = _kappa_plan(m, dimension, filters, scoped, w)
    elif m["anchor"] == "eval_score_created_at":
        p = _judge_score_plan(m, dimension, filters, scoped, w, breakdown)
    elif m["anchor"] == "judge_exec_created_at":
        p = _judge_exec_plan(m, dimension, filters, scoped, w, breakdown)
    elif m["anchor"] == "root_started_at":
        p = _run_plan(m, dimension, filters, scoped, w, breakdown)
    elif key in _SPEND_VALUE:
        p = _usage_plan(m, dimension, filters, scoped, w, unpriced, breakdown)
    elif key == "latency_p95_ms":
        p = _latency_plan(m, dimension, filters, scoped, w, breakdown)
    elif key == "pipeline_errors":
        p = _errors_plan(m, dimension, filters, scoped, w, breakdown)
    elif m["anchor"] == "ledger_period":
        p = _ledger_plan(m, dimension, filters, scoped, w, breakdown)
    else:
        p = _steps_plan(m, dimension, filters, scoped, w, breakdown)
    return {"metric": key, "dimension": dimension, "breakdown": breakdown, **p}


def sql_for(metric: str, window: Optional[dict] = None, dimension: str = "none", filters: Optional[dict] = None,
            scoped: bool = False) -> str:
    """The SQL text of `plan` (window: {"since": ..., "until": ...} SQL fragments, default the named parameters)."""
    return plan(metric, dimension, filters, scoped, window)["sql"]


def _kappa_rows(rows: list, dimension: str) -> list:
    """kappa per judge, per judge version or overall, from label rows (Rust's calibration op decides; fewer than the
    minimum labels give no row)."""
    import json
    from context_compiler import _core
    groups: dict = {}
    for jid, ver, model, kind, jl, hl in rows:
        key = {"none": "", "judge": jid, "judge_version": f"{jid}@{ver}"}[dimension]
        groups.setdefault(key, []).append({"metric": key or "all", "rubric_version": 0, "judge_model": "all", "kind": kind, "judge": jl, "human": hl})
    out = []
    for key, rs in groups.items():
        res = json.loads(_core.eval_op("calibration", json.dumps({"rows": rs})))
        for g in res["groups"]:
            if g.get("kappa") is not None and g["n"] >= res["min_labels"]:
                out.append({"key": key, "value": float(g["kappa"])})
    out.sort(key=lambda r: (-r["value"], r["key"]))
    return out


def run(conn: Any, p: dict, params: dict) -> list:
    """Execute a plan: `[{"key": str, "value": float | int}]`, time buckets by key, categories by value descending.
    `params`: since, until (period for the ledger), the run-set parameters when scoped and `f_<dimension>` lists."""
    if p["kind"] == "empty":
        return []
    if p["kind"] == "sum":
        parts = [run(conn, q, params) for q in p["parts"]]
        return [{"key": "", "value": sum(r[0]["value"] for r in parts if r)}] if any(parts) else []
    if p["kind"] == "ratio":
        saved, billed = run(conn, p["num"], params), run(conn, p["den"], params)
        if not saved and not billed:
            return []
        s, b = (saved[0]["value"] if saved else 0), (billed[0]["value"] if billed else 0)
        return [{"key": "", "value": s / (s + b) if s + b else 0.0}]
    rows = conn.execute(p["sql"], params).fetchall()
    if p["kind"] == "kappa":
        return _kappa_rows(rows, p["dimension"])
    if p["kind"] == "spend":
        priced = sp.price(sp.groups_of(rows))
        out = []
        for k, s in priced.items():
            if p["field"] == "cache_hit_rate":
                total = s["total_input_tokens"]
                v = s["cache_read_tokens"] / total if total else 0.0
            elif p["field"] == "billed_input":
                v = s["input_tokens"] + s["cache_read_tokens"] + s["cache_write_tokens"]
            else:
                v = s[p["field"]]
            out.append({"key": k, "value": v})
    else:
        out = [{"key": str(k), "value": float(v) if isinstance(v, float) else (int(v) if v is not None else 0)}
               for k, v in rows]
    if p["metric"] == "latency_p95_ms":
        out = [{"key": r["key"], "value": round(float(r["value"]))} for r in out]
    if p.get("breakdown"):
        for r in out:
            r["key"], _, r["series"] = r["key"].partition(SEP)
    time = p["dimension"] in ("day", "hour")
    out.sort(key=(lambda r: (r["key"], r.get("series", ""))) if time else (lambda r: (-r["value"], r["key"], r.get("series", ""))))
    return out
