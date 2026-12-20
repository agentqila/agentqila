"""Enforcement coverage storage (governance plan G-D): the roll-up of classified call nodes, targets and alert delivery.

Rust decides (`_core.coverage_op`): which bucket a node falls in (the versioned marker table), every percentage, the
trend, `no_traffic` and `not_measured`, the target limits, and the alert state machine (fire once per episode, clear
with a margin). This module reads aggregated node counts with SQL, hands them to Rust, writes the daily roll-up
(`cc_coverage_daily`, rewritten idempotently from `cc_exec_events`, so it is always recomputable) and the targets, and
delivers an alert through the existing channel (`cc_monitor_alerts` + its outbox, the feed and the install webhook).
It never reads or stores content: node types, bounded labels, ids and counts only.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import uuid
from typing import Any, Optional

from context_compiler import _core

logger = logging.getLogger("context_compiler.enforcement_coverage")

FLAG = "CC_ENFORCEMENT_COVERAGE"
MAX_DAYS = 90
#: Recent days rewritten on every refresh (a day is final once it is two days old); the first refresh of a workspace in a
#: process rewrites the whole window.
RECENT_DAYS = 2
REFRESH_TTL_S = 60.0
RULE = "coverage_below_target"
_lock = threading.Lock()
_last: dict = {}
_backfilled: set = set()


def op(name: str, payload: dict) -> dict:
    return json.loads(_core.coverage_op(name, json.dumps(payload, default=str)))


FEATURE_ID = "enforcement_coverage"


def flag_on(env: Optional[dict] = None) -> bool:
    """The install-level answer, decided by the Rust Feature Map (the row's own flag; default on)."""
    from context_compiler import features as _features
    return _features.flag_on(FEATURE_ID, False, env)


def enabled_for(conn: Any, workspace: str, env: Optional[dict] = None) -> bool:
    """The answer for one workspace: the Feature Map's `feature_state` with the admin narrowings (install, org, workspace
    switches in `cc_feature_state`) in force. Rust decides; this only gathers the inputs. Fails open to the install-level
    answer when the narrowings cannot be read (a read-only page never becomes writable by it)."""
    from context_compiler import feature_control, features as _features
    try:
        off = feature_control.narrowings(conn, _org_of(conn, workspace), workspace)
    except Exception:  # noqa: BLE001 - a store without the switch table has no narrowings
        conn.rollback()
        off = {}
    st = _features.states(_features.state_input_with(False, env, off), FEATURE_ID)
    return bool(st and st[0]["enabled"])


def schema() -> dict:
    return op("schema", {})


def _day(d: Any) -> str:
    return d.isoformat() if hasattr(d, "isoformat") else str(d)


# ------------------------------------------------------------------------------------------------------------ roll-up
_NODES_SQL = """
WITH execs AS (
  SELECT e.run_id, e.exec_id, max(e.type) AS type, max(e.label) AS label, min(e.ts) AS first_ts,
         CASE WHEN bool_or(e.fact->>'basis' = 'explicit') THEN 'explicit'
              WHEN bool_or(e.fact->>'basis' = 'observed') THEN 'observed'
              ELSE COALESCE(max(e.fact->>'basis'), '') END AS basis,
         bool_or(COALESCE(e.fact->>'decision_verified', '') = 'true') AS verified
  FROM cc_exec_events e
  WHERE e.workspace_id = %s AND e.ts >= %s AND e.ts < %s
    AND (e.type = 'model_call' OR (e.type = 'custom' AND e.label LIKE '%%:%%' AND split_part(e.label, ':', 1) = ANY(%s)))
  GROUP BY e.run_id, e.exec_id)
SELECT COALESCE(a.application_id, '') AS application_id, (x.first_ts AT TIME ZONE 'UTC')::date AS day, x.type,
       CASE WHEN x.type = 'custom' THEN left(x.label, 128) ELSE '' END AS label, x.basis, x.verified, count(*) AS n
FROM execs x LEFT JOIN cc_run_applications a ON a.run_id = x.run_id AND a.workspace_id = %s
WHERE x.first_ts >= %s AND x.first_ts < %s
GROUP BY 1, 2, 3, 4, 5, 6"""


def node_counts(conn: Any, workspace: str, d_from: dt.date, d_to: dt.date) -> list:
    """Aggregated node counts for the days [d_from, d_to) (UTC), one row per application, day, type, label and basis."""
    t0 = dt.datetime.combine(d_from, dt.time.min, tzinfo=dt.timezone.utc)
    t1 = dt.datetime.combine(d_to, dt.time.min, tzinfo=dt.timezone.utc)
    prefixes = list(op("schema", {})["marker_prefixes"])
    rows = conn.execute(_NODES_SQL, (workspace, t0 - dt.timedelta(days=1), t1 + dt.timedelta(days=1), prefixes,
                                     workspace, t0, t1)).fetchall()
    return [{"workspace_id": workspace, "application_id": r[0], "day": _day(r[1]), "node_type": r[2], "label": r[3] or "",
             "basis": r[4] or "", "verified": bool(r[5]), "n": int(r[6])} for r in rows]


def _org_of(conn: Any, workspace: str) -> str:
    r = conn.execute("SELECT org_id FROM cc_workspaces WHERE workspace_id = %s", (workspace,)).fetchone()
    return r[0] if r else ""


def rollup(conn: Any, workspace: str, d_from: dt.date, d_to: dt.date) -> int:
    """Rewrite the daily rows of [d_from, d_to) for one workspace from its nodes. Idempotent (delete the window, insert
    what the nodes say); the caller commits. Returns the number of rows written."""
    org = _org_of(conn, workspace)
    if not org:
        return 0
    out = op("classify", {"rows": node_counts(conn, workspace, d_from, d_to)})["rows"]
    conn.execute("DELETE FROM cc_coverage_daily WHERE workspace_id = %s AND day >= %s AND day < %s", (workspace, d_from, d_to))
    for r in out:
        conn.execute(
            """INSERT INTO cc_coverage_daily (org_id, workspace_id, scope_kind, scope_id, application_id, day, governed, bypass,
                   degraded, unsigned, unknown, attested, tripwire_armed, detail, classifier_version, updated_at)
               VALUES (%s, %s, 'workspace', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, NOW())
               ON CONFLICT (workspace_id, application_id, day) DO UPDATE SET governed = EXCLUDED.governed,
                   bypass = EXCLUDED.bypass, degraded = EXCLUDED.degraded, unsigned = EXCLUDED.unsigned,
                   unknown = EXCLUDED.unknown, attested = EXCLUDED.attested, tripwire_armed = EXCLUDED.tripwire_armed,
                   detail = EXCLUDED.detail, classifier_version = EXCLUDED.classifier_version, updated_at = NOW()""",
            (org, workspace, workspace, r["application_id"], r["day"], r["governed"], r["bypass"], r["degraded"], r["unsigned"],
             r["unknown"], r["attested"], bool(r["tripwire_armed"]), json.dumps(r["detail"]), r["classifier_version"]))
    return len(out)


def today(now_ms: int) -> dt.date:
    """The UTC day of an instant (the rollup's day boundary; the clock is always passed in)."""
    return dt.datetime.fromtimestamp(now_ms / 1000.0, dt.timezone.utc).date()


def refresh(conn: Any, workspace: str, now_ms: int, *, force: bool = False) -> bool:
    """Bring the daily rows up to date: the whole retained window the first time in this process, the recent days after
    that, at most once per REFRESH_TTL_S (single flight per workspace). The caller commits. True when it ran."""
    with _lock:
        last = _last.get(workspace, 0.0)
        if not force and now_ms / 1000.0 - last < REFRESH_TTL_S and workspace in _backfilled:
            return False
        first = workspace not in _backfilled
        _last[workspace] = now_ms / 1000.0
    d_to = today(now_ms) + dt.timedelta(days=1)
    d_from = d_to - dt.timedelta(days=MAX_DAYS if first or force else RECENT_DAYS)
    rollup(conn, workspace, d_from, d_to)
    with _lock:
        _backfilled.add(workspace)
    return True


def reset_cache() -> None:
    with _lock:
        _last.clear()
        _backfilled.clear()


# --------------------------------------------------------------------------------------------------------------- read
def read_daily(conn: Any, workspace: str, d_from: dt.date, d_to: dt.date, application: Optional[str] = None) -> list:
    sql = ("SELECT workspace_id, application_id, day, governed, bypass, degraded, unsigned, unknown, attested, tripwire_armed, "
           "detail, classifier_version FROM cc_coverage_daily WHERE workspace_id = %s AND day >= %s AND day <= %s")
    args: list = [workspace, d_from, d_to]
    if application is not None:
        sql += " AND application_id = %s"
        args.append(application)
    return [{"workspace_id": r[0], "application_id": r[1], "day": _day(r[2]), "governed": int(r[3]), "bypass": int(r[4]),
             "degraded": int(r[5]), "unsigned": int(r[6]), "unknown": int(r[7]), "attested": int(r[8]),
             "tripwire_armed": bool(r[9]), "detail": r[10] or {}, "classifier_version": int(r[11])}
            for r in conn.execute(sql + " ORDER BY day, application_id", tuple(args)).fetchall()]


def applications(conn: Any, workspace: str) -> dict:
    """{application_id: name} of the workspace (names are display only)."""
    try:
        return {r[0]: r[1] for r in conn.execute("SELECT application_id, name FROM cc_applications WHERE workspace_id = %s",
                                                 (workspace,)).fetchall()}
    except Exception:  # noqa: BLE001 - a store without the applications table has none
        conn.rollback()
        return {}


def list_targets(conn: Any, workspace: str) -> list:
    org = _org_of(conn, workspace)
    cols = ("id", "scope_kind", "scope_id", "target_pct", "min_calls", "window_days", "margin_pct", "alerts_on", "updated_by",
            "updated_at", "alert_state")
    rows = conn.execute(
        "SELECT id, scope_kind, scope_id, target_pct, min_calls, window_days, margin_pct, alerts_on, updated_by, updated_at, "
        "alert_state FROM cc_coverage_targets WHERE org_id = %s AND (workspace_id = %s OR scope_kind = 'org') "
        "ORDER BY scope_kind, scope_id", (org, workspace)).fetchall()
    out = []
    for r in rows:
        d = dict(zip(cols, r))
        d["updated_at"] = d["updated_at"].isoformat() if d["updated_at"] else None
        out.append(d)
    return out


def _target_for(targets: list, group_by: str, workspace: str) -> dict:
    """{group key: target payload for Rust}: an application target by application id, a workspace (or org) target by workspace."""
    out: dict = {}
    for t in targets:
        key = t["scope_id"] if t["scope_kind"] == "application" else workspace
        if (group_by == "application") != (t["scope_kind"] == "application"):
            continue
        out[key] = {"target_pct": t["target_pct"], "min_calls": t["min_calls"], "window_days": t["window_days"],
                    "margin_pct": t["margin_pct"], "alerts_on": t["alerts_on"]}
    return out


def report(conn: Any, workspace: str, days: int, group_by: str, now_ms: int, application: Optional[str] = None) -> dict:
    """The coverage report of the last `days` days (1..MAX_DAYS). Rust computes every figure."""
    days = max(1, min(int(days), MAX_DAYS))
    d_to = today(now_ms)
    d_from = d_to - dt.timedelta(days=days - 1)
    rows = read_daily(conn, workspace, d_from, d_to, application)
    names = applications(conn, workspace)
    known = [workspace] if group_by == "workspace" else sorted(names)
    if application is not None:
        known = [application]
    out = op("compute", {"rows": rows, "group_by": group_by, "known": known, "to_day": d_to.isoformat(),
                         "targets": _target_for(list_targets(conn, workspace), group_by, workspace)})
    for g in out["groups"]:
        g["name"] = names.get(g["key"], g["key"])
    if application is not None:
        out["application_known"] = application in names
    out.update({"days": days, "from": d_from.isoformat(), "to": d_to.isoformat(), "workspace": workspace})
    return out


def proxy_observed(conn: Any, workspace: str, days: int, now_ms: int) -> dict:
    """Runs the proxy recorded for the workspace in the window: a plain count shown beside the coverage figures. These runs
    went through governance by construction, so they are NOT a coverage percentage (the proxy cannot see a call that skipped it)."""
    days = max(1, min(int(days), MAX_DAYS))
    since = dt.datetime.fromtimestamp(now_ms / 1000.0, dt.timezone.utc) - dt.timedelta(days=days)
    try:
        n = conn.execute("SELECT count(*) FROM cc_run_workspaces w JOIN cc_runs r ON r.run_id = w.run_id "
                         "WHERE w.workspace_id = %s AND r.started_at >= %s", (workspace, since)).fetchone()[0]
    except Exception:  # noqa: BLE001 - a store without these tables has none
        conn.rollback()
        n = 0
    return {"runs": int(n)}


def put_target(conn: Any, workspace: str, body: dict, actor: str) -> dict:
    """Validate with Rust, then store (or remove, `target_pct: null`). Raises ValueError(code) on a refusal. Caller commits."""
    v = op("validate_target", body)
    if not v["ok"]:
        raise ValueError(json.dumps(v["errors"]))
    org = _org_of(conn, workspace)
    kind, sid = body["scope_kind"], body["scope_id"]
    if kind == "org":
        raise ValueError(json.dumps([{"field": "scope_kind", "code": "org_scope_unavailable"}]))
    if kind == "workspace" and sid != workspace:
        raise ValueError(json.dumps([{"field": "scope_id", "code": "not_this_workspace"}]))
    if kind == "application" and not conn.execute("SELECT 1 FROM cc_applications WHERE workspace_id = %s AND application_id = %s",
                                                  (workspace, sid)).fetchone():
        raise ValueError(json.dumps([{"field": "scope_id", "code": "unknown_application"}]))
    if v["clear"]:
        conn.execute("DELETE FROM cc_coverage_targets WHERE org_id = %s AND scope_kind = %s AND scope_id = %s", (org, kind, sid))
        return {"cleared": True, "scope_kind": kind, "scope_id": sid}
    t = v["target"]
    conn.execute(
        """INSERT INTO cc_coverage_targets (id, org_id, scope_kind, scope_id, workspace_id, target_pct, min_calls, window_days,
               margin_pct, alerts_on, updated_by, updated_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
           ON CONFLICT (org_id, scope_kind, scope_id) DO UPDATE SET target_pct = EXCLUDED.target_pct,
               min_calls = EXCLUDED.min_calls, window_days = EXCLUDED.window_days, margin_pct = EXCLUDED.margin_pct,
               alerts_on = EXCLUDED.alerts_on, updated_by = EXCLUDED.updated_by, updated_at = NOW()""",
        (f"cov_{uuid.uuid4().hex[:20]}", org, kind, sid, workspace, t["target_pct"], t["min_calls"], t["window_days"],
         t["margin_pct"], t["alerts_on"], (actor or "unknown")[:255]))
    return {"cleared": False, **t}


# -------------------------------------------------------------------------------------------------------------- alerts
def _series(conn: Any, workspace: str, target: dict, to: dt.date) -> list:
    d_from = to - dt.timedelta(days=MAX_DAYS)
    app = target["scope_id"] if target["scope_kind"] == "application" else None
    by_day: dict = {}
    for r in read_daily(conn, workspace, d_from, to, app):
        d = by_day.setdefault(r["day"], [0, 0])
        d[0] += r["governed"]
        d[1] += r["governed"] + r["bypass"] + r["degraded"] + r["unsigned"] + r["unknown"]
    return [{"day": k, "governed": v[0], "total": v[1]} for k, v in sorted(by_day.items())]


def evaluate_alerts(conn: Any, workspace: str, now_ms: int) -> dict:
    """Decide every alerting target of the workspace with the Rust state machine and deliver a fire or a clear once, through
    the existing alert feed and outbox. The caller commits. Returns {"fired": n, "cleared": n}."""
    from context_compiler import alert_jobs
    org = _org_of(conn, workspace)
    out = {"fired": 0, "cleared": 0}
    rows = conn.execute(
        "SELECT id, scope_kind, scope_id, target_pct, min_calls, window_days, margin_pct, alerts_on, alert_state "
        "FROM cc_coverage_targets WHERE org_id = %s AND workspace_id = %s AND alerts_on", (org, workspace)).fetchall()
    to = today(now_ms)
    for tid, kind, sid, pct, min_calls, window, margin, alerts_on, state in rows:
        target = {"target_pct": pct, "min_calls": min_calls, "window_days": window, "margin_pct": margin, "alerts_on": alerts_on}
        res = op("alert", {"series": _series(conn, workspace, {"scope_kind": kind, "scope_id": sid}, to), "target": target,
                           "state": state or {}, "now_ms": now_ms})
        if res["action"] == "none":
            continue
        alert_jobs.ensure_schema(conn)
        key = alert_jobs.alert_key(org, "workspace", workspace, {"rule": RULE, "subject": {"kind": "coverage_target", "id": tid},
                                                                  "reason": "below_target"})
        ts = dt.datetime.fromtimestamp(now_ms / 1000.0, dt.timezone.utc)
        channels = alert_jobs._channels(org)
        if res["action"] == "fire":
            conn.execute(
                """INSERT INTO cc_monitor_alerts (alert_key, org_id, scope_kind, scope_id, workspace_id, rule, severity, reason,
                       subject_kind, subject_id, state, first_seen, last_seen)
                   VALUES (%s, %s, 'workspace', %s, %s, %s, 'warning', 'below_target', 'coverage_target', %s, 'open', %s, %s)
                   ON CONFLICT (alert_key) DO UPDATE SET state = 'open', first_seen = EXCLUDED.first_seen,
                       last_seen = EXCLUDED.last_seen, resolved_at = NULL, acked_by = NULL, acked_at = NULL,
                       version = cc_monitor_alerts.version + 1""",
                (key, org, workspace, workspace, RULE, tid, ts, ts))
            alert_jobs._enqueue(conn, org, key, workspace, "opened", ts, channels)
            out["fired"] += 1
        else:
            row = conn.execute("UPDATE cc_monitor_alerts SET state = 'resolved', resolved_at = %s, version = version + 1 "
                               "WHERE alert_key = %s AND state <> 'resolved' RETURNING first_seen", (ts, key)).fetchone()
            if row:
                alert_jobs._enqueue(conn, org, key, workspace, "resolved", row[0], channels)
            out["cleared"] += 1
        conn.execute("UPDATE cc_coverage_targets SET alert_state = %s::jsonb WHERE id = %s", (json.dumps(res["state"]), tid))
    return out


def refresh_and_alert(conn: Any, workspace: str, now_ms: int) -> dict:
    """What the page read and the scheduled alert pass both call: refresh the roll-up, then evaluate alerts. Never raises
    into a read (a failure is logged and the stale rows are served)."""
    try:
        ran = refresh(conn, workspace, now_ms)
        alerts = evaluate_alerts(conn, workspace, now_ms) if ran else {"fired": 0, "cleared": 0}
        conn.commit()
        return {"refreshed": ran, **alerts}
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        logger.warning("coverage refresh failed: %s", type(e).__name__)
        return {"refreshed": False, "error": type(e).__name__}
