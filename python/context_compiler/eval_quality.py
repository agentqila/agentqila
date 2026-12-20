"""Online quality: per-metric thresholds, the facts behind a decision, and per-agent trends (evaluation v2, phase E5).

Rust decides (`crates/cc-embed/src/quality.rs`, actions `quality_*` of the embedded core): the closed metric list,
validation, the per-agent-over-workspace resolution, and the decision (breach, degraded, ok, not_enough_data,
not_measured) with its reason sentence and the two-evaluation confirmation. This module only
- keeps the thresholds of a workspace in `cc_eval_quality_thresholds`,
- loads the FACTS (value, n and spread of each metric in the current window, the equal window before it, the trailing 28
  days, and the same three one step earlier) with the readers of `eval_agentic` (nothing new is measured here), and
- draws the per-bucket points of a trend (UTC-aligned buckets, honest gaps: a bucket with no observation is
  `value: null, n: 0`, never interpolated).

Nothing here calls a model and nothing stores content.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from context_compiler import embedded_core

logger = logging.getLogger("context_compiler.eval_quality")

TABLE_SQL = """CREATE TABLE IF NOT EXISTS cc_eval_quality_thresholds (
    workspace_id VARCHAR(48) PRIMARY KEY,
    settings     JSONB NOT NULL DEFAULT '{}',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   VARCHAR(255) NOT NULL DEFAULT 'system'
)"""
WINDOWS = {"24h": 24, "7d": 168, "30d": 720}
DEFAULT_WINDOW = "7d"
BASELINE_HOURS = 28 * 24
STEP_HOURS = 24  # "one evaluation earlier": the facts as they were a day ago (an evaluation runs at most daily-significant)
MAX_AGENTS = 50
MAX_BUCKETS = 168
BUCKETS = {"1h": ("hour", 1), "1d": ("day", 24)}
CACHE_TTL_S = 60.0
JUDGED = ("plan_adherence", "task_completion", "answer_relevancy")
MECHANICAL = ("tool_call_correctness", "step_efficiency", "trajectory_match")
_cache: dict = {}
_eval_cache: dict = {}
_flights: dict = {}
_cache_lock = threading.Lock()


class QualityError(Exception):
    """A refused change. `code` is stable, `errors` the exact reasons shown on the page."""

    def __init__(self, code: str, errors: list, status: int = 422):
        super().__init__(code)
        self.code, self.errors, self.status = code, errors, status


def core(action: str, value: dict) -> dict:
    out = embedded_core.handle("application_config", action=action, input=value)
    if out.get("ok") is not True:
        raise QualityError(out.get("error") or "quality_core_unavailable", [out.get("error") or "quality_core_unavailable"], 503)
    out.pop("ok", None)
    return out


def options() -> dict:
    return core("quality_options", {})


def resolve(settings: dict, agent: str = "") -> list:
    """The effective config of every metric for a workspace (agent "") or one agent: an agent's own field beats the default (Rust)."""
    return core("quality_resolve", {"defaults": settings["defaults"], "agents": settings["agents"], "agent": agent})["metrics"]


# ---- storage -----------------------------------------------------------------------------------------------------
def load(conn: Any, ws: str) -> dict:
    if conn.execute("SELECT to_regclass('cc_eval_quality_thresholds') IS NULL").fetchone()[0]:  # not created yet: nothing is set
        row = None
    else:
        row = conn.execute("SELECT settings, updated_at, updated_by FROM cc_eval_quality_thresholds WHERE workspace_id = %s", (ws,)).fetchone()
    if not row:
        return {"defaults": {}, "agents": {}, "window": DEFAULT_WINDOW, "updated_at": None, "updated_by": None}
    s = row[0] if isinstance(row[0], dict) else {}
    at = row[1].isoformat() if hasattr(row[1], "isoformat") else row[1]
    return {"defaults": dict(s.get("defaults") or {}), "agents": dict(s.get("agents") or {}),
            "window": s.get("window") if s.get("window") in WINDOWS else DEFAULT_WINDOW, "updated_at": at, "updated_by": row[2]}


def validate(body: Any) -> dict:
    """The body `{defaults: {metric: cfg|null}, agents: {agent: {metric: cfg|null}}, window}` checked by Rust, or QualityError."""
    if not isinstance(body, dict) or set(body) - {"defaults", "agents", "window"}:
        raise QualityError("invalid_thresholds", ['send {"defaults": {...}, "agents": {...}, "window": "7d"}'], 400)
    errors: list = []
    out: dict = {"defaults": {}, "agents": {}, "window": DEFAULT_WINDOW}
    window = body.get("window", DEFAULT_WINDOW)
    if window not in WINDOWS:
        errors.append("window: use 24h, 7d or 30d")
    else:
        out["window"] = window

    def one(label: str, metric: str, cfg: Any):
        try:
            ok = core("quality_validate", {"metric": metric, "config": cfg})
        except QualityError as e:
            errors.append(f"{label}{metric}: {e.code}")
            return None
        return ok if ok else None

    defaults = body.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise QualityError("invalid_thresholds", ["defaults must be an object"], 400)
    for metric, cfg in defaults.items():
        if cfg is not None and (v := one("", str(metric), cfg)) is not None:
            out["defaults"][str(metric)] = v
    agents = body.get("agents") or {}
    if not isinstance(agents, dict) or len(agents) > MAX_AGENTS:
        raise QualityError("invalid_thresholds", [f"agents must be an object of at most {MAX_AGENTS} agents"], 400)
    for agent, metrics in agents.items():
        if not str(agent).strip() or len(str(agent)) > 128 or not isinstance(metrics, dict):
            errors.append("agents: an agent name is 1 to 128 characters with an object of metrics")
            continue
        for metric, cfg in metrics.items():
            if cfg is not None and (v := one(f"{agent}: ", str(metric), cfg)) is not None:
                out["agents"].setdefault(str(agent), {})[str(metric)] = v
    if errors:
        raise QualityError("invalid_thresholds", errors)
    return out


def save(conn: Any, ws: str, body: Any, actor: str) -> dict:
    settings = validate(body)
    conn.execute("""INSERT INTO cc_eval_quality_thresholds (workspace_id, settings, updated_at, updated_by)
                    VALUES (%s, %s::jsonb, NOW(), %s)
                    ON CONFLICT (workspace_id) DO UPDATE SET settings = EXCLUDED.settings, updated_at = NOW(),
                    updated_by = EXCLUDED.updated_by""", (ws, json.dumps(settings), (actor or "unknown")[:255]))
    return settings


def view(conn: Any, ws: str, can_edit: bool) -> dict:
    row = load(conn, ws)
    o = options()
    resolved = resolve(row, "")
    per_agent = {a: resolve(row, a)
                 for a in sorted(row["agents"])}
    return {"workspace_id": ws, "metrics": o["metrics"], "decisions": o["decisions"], "default_margin": o["default_margin"],
            "default_min_n": o["default_min_n"], "recovery": o["recovery"], "margin_bounds": o["margin_bounds"],
            "min_n_bounds": o["min_n_bounds"], "windows": list(WINDOWS), "window": row["window"], "defaults": row["defaults"],
            "agents": row["agents"], "effective": resolved, "effective_by_agent": per_agent, "can_edit": can_edit,
            "edit_privilege": "config", "updated_at": row["updated_at"], "updated_by": row["updated_by"]}


# ---- facts -------------------------------------------------------------------------------------------------------
def eval_ws(ws: str) -> str:
    return "default" if ws in ("", "ws_default") else ws


def hierarchy_of(conn: Any, ws: str) -> Optional[dict]:
    """None in a local install (no filter); else the workspace with every namespace (the whole workspace, not one slice)."""
    if ws in ("", "default"):
        return None
    ids = [r[0] for r in conn.execute("SELECT namespace_id FROM cc_namespaces").fetchall()]
    return {"workspace": ws, "namespaces": sorted(set(ids) | {"ns_unassigned"})}


def _sd_rows(conn: Any, ws: str, hours: int, offset: int, agent: str, hierarchy: Optional[dict]) -> dict:
    from context_compiler import eval_agentic as ea
    wsql, wargs = ea.win("e.created_at", hours, offset)
    sql = ("SELECT e.metric, STDDEV_SAMP(e.score) FROM cc_eval_scores e WHERE e.workspace_id = %s AND e.run_id LIKE 'prod-%%' "
           "AND e.trace_ref IS NOT NULL AND NOT e.unscored AND e.score IS NOT NULL AND " + wsql + " AND (%s = '' OR e.agent = %s)")
    args: list = [eval_ws(ws), *wargs, agent, agent]
    if hierarchy is not None:
        from context_compiler.eval_scope import trace_hierarchy_predicate
        pred, pargs = trace_hierarchy_predicate("e.trace_ref", hierarchy)
        sql += " AND " + pred
        args += pargs
    rows, err = ea._query(conn, sql + " GROUP BY e.metric", args)
    return {} if err else {m: float(sd) for m, sd in rows if sd is not None}


def figures(conn: Any, ws: str, hours: int, offset: int, agent: str = "", hierarchy: Optional[dict] = None) -> dict:
    """{metric: {"value", "n", "sd"?}} for the metrics with at least one observation in [now - offset - hours, now - offset)."""
    from context_compiler import eval_agentic as ea
    rows = [ea.cache_figure(conn, hours, hierarchy, agent, offset)]
    rows += ea.tool_figures(conn, hours, hierarchy, agent, offset)
    rows.append(ea.rework_figure(conn, hours, hierarchy, agent, ws, offset))
    rows += ea.eval_figures(conn, eval_ws(ws), hours, hierarchy, agent, "metadata", offset)
    sds = _sd_rows(conn, ws, hours, offset, agent, hierarchy)
    out: dict = {}
    for r in rows:
        if r["metric"] in KNOWN and r["value"] is not None and r["n"] > 0:
            f = {"value": r["value"], "n": r["n"]}
            if r["metric"] in sds:
                f["sd"] = round(min(0.5, sds[r["metric"]] / (5.0 if r["metric"] in JUDGED else 1.0)), 4)
            out[r["metric"]] = f
    return out


KNOWN = ("tool_success", "tool_call_validity", "no_rework", "cache_read_share", *JUDGED, *MECHANICAL)


def _windows(hours: int, step: int) -> dict:
    """The three comparison windows as (hours, offset) at `step` hours before now."""
    return {"current": (hours, step), "previous": (hours, hours + step), "baseline": (BASELINE_HOURS, hours + step)}


def evaluate(conn: Any, ws: str, settings: Optional[dict] = None) -> dict:
    """`{"items": [decision], "measured": n_metrics_with_data, "window": "7d"}` for one workspace: its enabled workspace
    metrics and every enabled metric of an agent override. Nothing is decided for a disabled metric."""
    s = settings if settings is not None else load(conn, ws)
    window = s["window"]
    hours = WINDOWS[window]
    hierarchy = hierarchy_of(conn, ws)
    memo: dict = {}

    def figs(agent: str, h: int, off: int) -> dict:
        key = (agent, h, off)
        if key not in memo:
            memo[key] = figures(conn, ws, h, off, agent, hierarchy)
        return memo[key]

    def facts(agent: str, step: int) -> dict:
        out: dict = {}
        for name, (h, off) in _windows(hours, step).items():
            out[name] = figs(agent, h, off)
        return out

    items: list = []
    for agent in ["", *sorted(s["agents"])]:
        eff = resolve(s, agent)
        enabled = [e for e in eff if e["enabled"]]
        if not enabled:
            continue
        now_f, prior_f = facts(agent, 0), facts(agent, STEP_HOURS)
        for e in enabled:
            m = e["metric"]
            pick = lambda f, k: f[k].get(m)  # noqa: E731
            item = {"metric": m, "agent": agent, "workspace": ws, "window": window, "floor": e["floor"], "margin": e["margin"],
                    "min_n": e["min_n"], "facts": {k: pick(now_f, k) for k in ("current", "previous", "baseline")},
                    "prior": {k: pick(prior_f, k) for k in ("current", "previous", "baseline")}}
            items.append(item)
    decided = core("quality_decide", {"items": items})["results"] if items else []
    measured = len(figs("", hours, 0))
    return {"items": decided, "measured": measured, "window": window, "inputs": items}


def monitor_facts(conn: Any, ws: str) -> Optional[dict]:
    """The `quality` block of the roll-up's evaluation facts for a workspace: `{"measured": n, "items": [rust input items]}`
    (the roll-up decides again through the same Rust function). Cached for CACHE_TTL_S: monitor views are read often."""
    def fresh():
        hit = _cache.get(ws)
        return hit[1] if hit and time.monotonic() - hit[0] < CACHE_TTL_S else None

    with _cache_lock:
        got = fresh()
        flight = _flights.setdefault(ws, threading.Lock())
    if got is not None:
        return got
    with flight:  # single flight per workspace: concurrent roll-ups share one evaluation (~1.5 s, ~100 statements)
        with _cache_lock:
            got = fresh()
        if got is not None:
            return got
        now = time.monotonic()
        try:
            r = evaluate(conn, ws)
            out = {"measured": r["measured"], "items": r["inputs"]}
        except Exception as e:
            logger.warning("quality facts unreadable: %s", type(e).__name__)
            try:
                conn.rollback()
            except Exception:
                pass
            return None
        with _cache_lock:
            _cache[ws] = (now, out)
        return out


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
        _eval_cache.clear()


def _evaluate_cached(conn: Any, ws: str, settings: dict) -> dict:
    """evaluate() for trend(): one workspace's decision is the same for every metric of a trends page, but evaluate() costs
    ~200 statements; share it for CACHE_TTL_S per (workspace, settings). Failures are not cached."""
    key = (ws, json.dumps(settings, sort_keys=True, default=str))
    now = time.monotonic()
    with _cache_lock:
        hit = _eval_cache.get(key)
        if hit and now - hit[0] < CACHE_TTL_S:
            return hit[1]
    out = evaluate(conn, ws, settings)
    with _cache_lock:
        if len(_eval_cache) > 64:
            _eval_cache.clear()
        _eval_cache[key] = (now, out)
    return out


# ---- trends ------------------------------------------------------------------------------------------------------
def parse_span(raw: str, table: dict) -> Optional[int]:
    return table.get((raw or "").strip().lower())


def bucket_starts(now: datetime, hours: int, unit: str) -> list:
    """UTC-aligned bucket start times covering the last `hours`, oldest first; the last one is the (partial) current bucket."""
    now = now.astimezone(timezone.utc)
    cur = now.replace(minute=0, second=0, microsecond=0)
    step = timedelta(hours=1)
    if unit == "day":
        cur = cur.replace(hour=0)
        step = timedelta(days=1)
    first = (now - timedelta(hours=hours))
    starts = []
    t = cur
    while t + step > first:
        starts.append(t)
        t -= step
    return sorted(starts)[-MAX_BUCKETS:]


def _bucket_rows(conn: Any, ws: str, metric: str, agent: str, since: datetime, unit: str, hierarchy: Optional[dict]) -> tuple:
    """({bucket start: (value, n)}, basis, error or None) of one metric since `since`, grouped by the UTC `unit`."""
    from context_compiler import eval_agentic as ea
    trunc = f"date_trunc('{unit}', %s AT TIME ZONE 'UTC')"  # unit is one of two fixed words, never user text
    if metric in ("tool_success", "tool_call_validity"):
        pred, pargs = ea._run_pred(hierarchy, "s.run_id", per_row=True)
        b = trunc % "s.start_time"
        if metric == "tool_success":
            b = trunc % "t.start_time"  # the outer query reads the sub-select t
            sql = (f"SELECT {b}, COUNT(*) FILTER (WHERE tracked), COUNT(*) FILTER (WHERE tracked AND failed) FROM ("
                   "SELECT s.start_time, (s.end_time IS NOT NULL AND (s.task_completed IS NOT NULL OR (s.metadata->>'error_tracked' = 'true') IS TRUE)) AS tracked, "
                   "(s.task_completed IS FALSE OR COALESCE(cardinality(s.error_patterns), 0) > 0) AS failed FROM cc_spans s "
                   "WHERE s.kind = 'tool' AND s.start_time >= %s AND (%s = '' OR s.agent_id = %s) AND " + pred + ") t GROUP BY 1")
            rows, err = ea._query(conn, sql, [since, agent, agent, *pargs])
            return {r[0]: ((1 - r[2] / r[1]) if r[1] else None, int(r[1])) for r in rows}, "mechanical", err
        sql = (f"SELECT {b}, COALESCE(SUM(s.tool_calls_total), 0), COALESCE(SUM(s.tool_calls_valid), 0) FROM cc_spans s "
               "WHERE s.kind = 'tool' AND s.start_time >= %s AND (%s = '' OR s.agent_id = %s) AND " + pred + " GROUP BY 1")
        rows, err = ea._query(conn, sql, [since, agent, agent, *pargs])
        return {r[0]: ((r[2] / r[1]) if r[1] else None, int(r[1])) for r in rows}, "heuristic", err
    if metric == "cache_read_share":
        if agent:
            return {}, "mechanical", "cache reads are not recorded per agent"
        pred, pargs = ea._run_pred(hierarchy, "r.run_id")
        sql = (f"SELECT {trunc % 'r.started_at'}, COALESCE(SUM(r.cache_read_tokens), 0), "
               "COALESCE(SUM(r.input_tokens + r.cache_read_tokens + r.cache_write_tokens), 0), COALESCE(SUM(r.requests), 0) "
               "FROM cc_runs r WHERE r.requests > 0 AND r.started_at >= %s AND " + pred + " GROUP BY 1")
        rows, err = ea._query(conn, sql, [since, *pargs])
        return {r[0]: ((r[1] / r[2]) if r[2] else None, int(r[3])) for r in rows}, "mechanical", err
    if metric == "no_rework":
        if agent:
            return {}, "heuristic", "rework is not recorded per agent"
        if hierarchy is None:
            sql = (f"SELECT {trunc % 'window_start'}, COALESCE(SUM(calls), 0), COALESCE(SUM(rework), 0) FROM cc_quality_signals "
                   "WHERE scope = 'workspace' AND window_start >= %s GROUP BY 1")
            args: list = [since]
        else:
            pred, pargs = ea._run_pred(hierarchy, "(CASE WHEN q.run_id ~ " + ea._UUID + " THEN q.run_id::uuid END)", per_row=True)
            sql = (f"SELECT {trunc % 'q.window_start'}, COALESCE(SUM(q.calls), 0), COALESCE(SUM(q.rework), 0) FROM cc_quality_signals q "
                   "WHERE q.scope = 'run' AND q.window_start >= %s AND " + pred + " GROUP BY 1")
            args = [since, *pargs]
        rows, err = ea._query(conn, sql, args)
        return {r[0]: ((1 - min(r[2], r[1]) / r[1]) if r[1] else None, int(r[1])) for r in rows}, "heuristic", err
    # judged and mechanical eval scores of sampled production traces
    sql = (f"SELECT {trunc % 'e.created_at'}, COUNT(*), AVG(e.score), BOOL_OR(e.judge_provider NOT IN ('local', 'none', 'stub', '')) "
           "FROM cc_eval_scores e WHERE e.workspace_id = %s AND e.run_id LIKE 'prod-%%' AND e.trace_ref IS NOT NULL "
           "AND NOT e.unscored AND e.score IS NOT NULL AND e.metric = %s AND e.created_at >= %s AND (%s = '' OR e.agent = %s)")
    args = [eval_ws(ws), metric, since, agent, agent]
    if hierarchy is not None:
        from context_compiler.eval_scope import trace_hierarchy_predicate
        pred, pargs = trace_hierarchy_predicate("e.trace_ref", hierarchy)
        sql += " AND " + pred
        args += pargs
    rows, err = ea._query(conn, sql + " GROUP BY 1", args)
    scale = 5.0 if metric in JUDGED else 1.0
    return {r[0]: ((float(r[2]) / scale) if r[1] else None, int(r[1])) for r in rows}, ("judged" if metric in JUDGED else "mechanical"), err


def trend(conn: Any, ws: str, metric: str, agent: str, window_hours: int, unit: str, now: Optional[datetime] = None,
          settings: Optional[dict] = None) -> dict:
    """The per-bucket points of one metric (and agent) with the threshold line and the latest decision. A bucket without
    observations is a gap: `value: null, n: 0` (no interpolation). `t` is the UTC start of the bucket."""
    if metric not in KNOWN:
        raise QualityError("unknown_metric", ["unknown metric"], 422)
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    step_h = BUCKETS["1h" if unit == "hour" else "1d"][1]
    starts = bucket_starts(now, window_hours, unit)
    s = settings if settings is not None else load(conn, ws)
    eff = {e["metric"]: e for e in resolve(s, agent)}[metric]
    hierarchy = hierarchy_of(conn, ws)
    rows, basis, err = _bucket_rows(conn, ws, metric, agent, starts[0], unit, hierarchy)
    norm = {(k if k.tzinfo else k.replace(tzinfo=timezone.utc)).astimezone(timezone.utc): v for k, v in rows.items()}
    points = []
    for t in starts:
        value, n = norm.get(t, (None, 0))
        if value is None:
            n = 0
        points.append({"t": t.isoformat().replace("+00:00", "Z"), "value": None if value is None else round(float(value), 4), "n": int(n),
                       "basis": basis, "partial": t + timedelta(hours=step_h) > now})
    min_n = eff["min_n"]
    for p in points:
        p["low_n"] = 0 < p["n"] < min_n
    decision = None
    decision_error = ""
    if eff["enabled"]:
        try:
            r = _evaluate_cached(conn, ws, {**s, "defaults": s["defaults"], "agents": s["agents"]})
            decision = next((x for x in r["items"] if x["metric"] == metric and x["agent"] == agent), None)
        except Exception as e:
            logger.warning("trend decision unreadable: %s", type(e).__name__)
            decision_error = "the decision for this metric could not be read"
            try:
                conn.rollback()
            except Exception:
                pass
    return {"metric": metric, "label": next((m["label"] for m in options()["metrics"] if m["metric"] == metric), metric), "agent": agent,
            "window_hours": window_hours, "bucket": "1h" if unit == "hour" else "1d", "bucket_basis": "UTC", "basis": basis, "points": points,
            "threshold": {"enabled": eff["enabled"], "floor": eff["floor"], "margin": eff["margin"], "min_n": eff["min_n"], "source": eff["source"]},
            "decision": decision, "reason": err or decision_error or ("" if any(p["n"] for p in points) else "no observation of this metric in this window")}
