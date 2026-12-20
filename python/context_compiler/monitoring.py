"""Monitoring roll-ups and control-tower views (enterprise model section 3, decision D-E2).

One monitoring model rendered at four levels (organization, department, workspace, application). This module gathers
content-free aggregate FACTS with SQL, bounded by the caller's scope (the ids `monitoring_scope.scope_for` resolved;
every query carries `= ANY(ids)`, the scope predicate), and asks Rust (`cc_embed::rollup`, through the
`application_config` op, actions `rollup_options` / `rollup_evaluate`) for every status, reason code, explanation,
application integration state, freshness state and alert. Python decides nothing.

Cost of a view: one pass per fact family over the scope's ids, each on an existing index (cc_budget_ledger by period,
cc_runs by started_at joined on the run_workspaces primary key, cc_run_applications / cc_application_use_minutes by
application, cc_agent_instances by application, cc_eval_runs by workspace, cc_reident_requests by workspace). Facts are
cached (single-flight, TTL) by the API layer under a key that includes the scope; verdicts are re-evaluated on each
read so freshness ages honestly.

Privacy: person-granular numbers (members, disabled identities, expiring personal tokens) are withheld for any group
whose aggregate-only floor (group_floor_wire.aggregate_floor / privacy_stage) is not met: the identity signal is then
not reported and the numbers are null with `withheld: "aggregate_only"`.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from context_compiler import embedded_core, group_floor_wire, metric_defs, privacy_stage

WINDOW_S = {"24h": 86_400, "7d": 7 * 86_400, "30d": 30 * 86_400}
EXPIRING_S = 7 * 86_400
MAX_LIST = 500


class MonitorError(Exception):
    """A fixed error code (never driver text)."""


def _core(action: str, value: dict) -> dict:
    out = embedded_core.handle("application_config", action=action, input=value)
    if out.get("ok") is not True:
        raise MonitorError(out.get("error") or "rollup_core_unavailable")
    out.pop("ok", None)
    return out


def options() -> dict:
    """The closed lists (levels, statuses, windows, severities, reason codes, alert rules) and default thresholds."""
    return _core("rollup_options", {})


def window(value: Optional[str]) -> str:
    if value in (None, ""):
        return "7d"
    if value not in WINDOW_S:
        raise MonitorError("invalid_window")
    return value


_TABLES: dict = {}


def _has(conn: Any, table: str) -> bool:
    if table not in _TABLES:
        _TABLES[table] = bool(conn.execute("SELECT to_regclass(%s) IS NOT NULL", (table,)).fetchone()[0])
    return _TABLES[table]


def _n(v: Any) -> int:
    try:
        return max(int(v or 0), 0)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------------------------------------------- facts
def _rw_join(local: bool) -> str:
    return """LEFT JOIN cc_run_workspaces rw ON rw.run_id = r.run_id""" if local else """JOIN cc_run_workspaces rw ON rw.run_id = r.run_id"""


def _ws_of(local: bool) -> str:
    """A run's workspace. A local install's runs that predate attribution have no cc_run_workspaces row; as everywhere else
    (spec 4.3, cost_store) they belong to ws_default."""
    return "COALESCE(rw.workspace_id, 'ws_default')" if local else "rw.workspace_id"


def gather(conn: Any, workspace_ids: list, application_ids: list, win: str, now: Optional[float] = None,
           local: bool = False) -> dict:
    """Per-workspace and per-application facts for the scope's ids, one aggregate query per family.
    `{"as_of", "window", "workspaces": {ws: {...}}, "applications": {app: {...}}}`."""
    now = time.time() if now is None else now
    since = datetime.fromtimestamp(now - WINDOW_S[win], tz=timezone.utc)
    ws_ids = sorted(set(workspace_ids))[:5000]
    app_ids = sorted(set(application_ids))[:5000]
    ws: dict = {}
    for wid, name, dep in conn.execute(
            f"""SELECT w.workspace_id, w.name, {'d.department_id' if _has(conn, 'cc_workspace_departments') else 'NULL'}
                FROM cc_workspaces w
                {'LEFT JOIN cc_workspace_departments d ON d.workspace_id = w.workspace_id' if _has(conn, 'cc_workspace_departments') else ''}
                WHERE w.workspace_id = ANY(%s)""", (ws_ids,)).fetchall():
        ws[wid] = {"id": wid, "name": name, "department_id": dep, "spent_micros": 0, "metered_micros": 0, "limit_micros": None,
                   "forecast_micros": None, "runs": 0, "failed": 0, "denied": 0, "eval_runs": 0, "eval_failed": 0,
                   "pending_reident": 0, "mode_changes": 0, "members": 0, "disabled": 0, "expiring_tokens": 0,
                   "mode": "standard", "floor": None}
    ids = sorted(ws)
    period = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m")
    if ids:
        # Spend = the priced usage Cost shows (cost_store.workspace_spend, same WS_KEY/USAGE_JOIN) for the budget's
        # month; the budget ledger is only what enforcement metered, kept apart as `metered_micros`.
        from context_compiler import cost_store
        month_start = datetime.strptime(period + "-01", "%Y-%m-%d").replace(tzinfo=timezone.utc)
        priced = cost_store.workspace_spend(conn, month_start)
        for wid in ids:
            ws[wid]["spent_micros"] = _n(round(float((priced.get(wid) or {}).get("cost_usd", 0.0)) * 1_000_000))
        for wid, micros in conn.execute(
                """SELECT workspace_id, SUM(usd_micros) FROM cc_budget_ledger WHERE period = %s AND workspace_id = ANY(%s)
                   GROUP BY 1""", (period, ids)).fetchall():
            ws[wid]["metered_micros"] = _n(micros)
        _budgets(conn, ws, ids, now)
        # Runs, failed runs and denied calls (shared definitions, cc_observe::metric_defs): top-level runs that STARTED
        # in the window; failed = the run or one of its sub-agents errored; denied = blocked calls of the whole family.
        root_at = metric_defs.anchor_column("runs")
        for wid, total, failed, denied in conn.execute(
                f"""SELECT {_ws_of(local)}, COUNT(*) FILTER (WHERE r.parent_run_id IS NULL),
                          COUNT(DISTINCT t.run_id) FILTER (WHERE r.errors > 0), COALESCE(SUM(r.blocked), 0)
                   FROM cc_runs r
                   JOIN cc_runs t ON t.run_id = COALESCE(r.parent_run_id, r.run_id) AND t.parent_run_id IS NULL
                   {_rw_join(local).replace("rw.run_id = r.run_id", "rw.run_id = t.run_id")}
                   WHERE t.{root_at} >= %s AND {_ws_of(local)} = ANY(%s) GROUP BY 1""",
                (since, ids)).fetchall():
            ws[wid].update(runs=_n(total), failed=_n(failed), denied=_n(denied))
        if _has(conn, "cc_eval_runs"):
            for wid, total, failed in conn.execute(
                    """SELECT workspace_id, COUNT(*), COUNT(*) FILTER (WHERE status = 'failed') FROM cc_eval_runs
                       WHERE workspace_id = ANY(%s) AND created_at >= %s GROUP BY 1""", (ids, since)).fetchall():
                ws[wid].update(eval_runs=_n(total), eval_failed=_n(failed))
        if _has(conn, "cc_eval_scores"):  # online quality (evaluation v2 E5): figures and thresholds; Rust decides in the roll-up
            from context_compiler import eval_quality
            for wid in ids:
                q = eval_quality.monitor_facts(conn, wid)
                if q:
                    ws[wid]["quality"] = q
        if _has(conn, "cc_reident_requests"):
            for wid, c in conn.execute(
                    """SELECT workspace_id, COUNT(*) FROM cc_reident_requests WHERE status = 'requested'
                       AND workspace_id = ANY(%s) GROUP BY 1""", (ids,)).fetchall():
                ws[wid]["pending_reident"] = _n(c)
        if _has(conn, "cc_privacy_audit"):
            for wid, c in conn.execute(
                    """SELECT workspace_id, COUNT(*) FROM cc_privacy_audit WHERE workspace_id = ANY(%s) AND ts >= %s
                       AND mode_after IS NOT NULL GROUP BY 1""", (ids, since)).fetchall():
                ws[wid]["mode_changes"] = _n(c)
        for wid, members, disabled in conn.execute(
                """SELECT m.workspace_id, COUNT(*), COUNT(*) FILTER (WHERE p.status = 'disabled')
                   FROM cc_workspace_members m JOIN cc_principals p ON p.principal_id = m.principal_id
                   WHERE m.workspace_id = ANY(%s) GROUP BY 1""", (ids,)).fetchall():
            ws[wid].update(members=_n(members), disabled=_n(disabled))
        for wid, c in conn.execute(
                """SELECT workspace_id, COUNT(*) FROM cc_workspace_tokens WHERE workspace_id = ANY(%s)
                   AND revoked_at IS NULL AND expires_at > %s AND expires_at <= %s GROUP BY 1""",
                (ids, datetime.fromtimestamp(now, tz=timezone.utc),
                 datetime.fromtimestamp(now + EXPIRING_S, tz=timezone.utc))).fetchall():
            ws[wid]["expiring_tokens"] = _n(c)
        for wid in ids:
            p = privacy_stage.of(conn, wid)
            ws[wid]["mode"] = str(p.mode)
            ws[wid]["floor"] = group_floor_wire.aggregate_floor(conn, wid)
    apps = _applications(conn, app_ids, since, now) if app_ids and _has(conn, "cc_applications") else {}
    return {"as_of": int(now), "window": win, "period": period, "workspaces": ws, "applications": apps}


def _budgets(conn: Any, ws: dict, ids: list, now: float) -> None:
    from context_compiler import budgets
    rows = conn.execute("""SELECT workspace_id, limit_usd, warn_pct, enforce FROM cc_workspace_budgets
                           WHERE workspace_id = ANY(%s)""", (ids,)).fetchall()
    for wid, limit_usd, warn_pct, enforce in rows:
        st = budgets.status_of({"workspace": wid, "limit_usd": float(limit_usd), "warn_pct": warn_pct, "enforce": enforce},
                               ws[wid]["spent_micros"], now)
        ws[wid]["limit_micros"] = int(round(float(limit_usd) * 1_000_000))
        ws[wid]["forecast_micros"] = st.get("forecast_micros")


def _applications(conn: Any, app_ids: list, since: datetime, now: float) -> dict:
    presence = _has(conn, "cc_agent_instances")
    out: dict = {}
    sql = f"""SELECT a.application_id, a.workspace_id, a.name, a.environment, a.status, a.integration_mode, a.version,
               (SELECT COUNT(*) FROM jsonb_object_keys(CASE WHEN jsonb_typeof(a.agents) = 'object' THEN a.agents ELSE '{{}}'::jsonb END)),
               {'i.connected, i.hb_age, i.drift' if presence else 'NULL, NULL, NULL'},
               r.last_age, r.runs
        FROM cc_applications a
        {'''LEFT JOIN LATERAL (SELECT COUNT(DISTINCT agent_id) FILTER (WHERE last_seen > NOW() - INTERVAL '15 minutes') AS connected,
                  EXTRACT(EPOCH FROM NOW() - MAX(last_seen)) AS hb_age,
                  COUNT(*) FILTER (WHERE config_version <> a.version) AS drift
              FROM cc_agent_instances WHERE application_id = a.application_id) i ON TRUE''' if presence else ''}
        LEFT JOIN LATERAL (SELECT EXTRACT(EPOCH FROM NOW() - MAX(attributed_at)) AS last_age,
                  COUNT(*) FILTER (WHERE attributed_at >= %s) AS runs
              FROM cc_run_applications WHERE application_id = a.application_id) r ON TRUE
        WHERE a.application_id = ANY(%s)"""
    for (aid, wid, name, env, status, mode, version, expected, connected, hb, drift, last_age, runs) in conn.execute(
            sql, (since, app_ids)).fetchall():
        out[aid] = {"id": aid, "workspace_id": wid, "name": name, "environment": env, "active": status == "active",
                    "integration_mode": mode, "config_version": version, "agents_expected": _n(expected),
                    "agents_connected": _n(connected), "heartbeat_age_s": None if hb is None else int(hb),
                    "last_run_age_s": None if last_age is None else int(last_age), "ever_run": last_age is not None,
                    "runs": _n(runs), "config_drift": _n(drift), "allow": 0, "deny": 0, "would_deny": 0}
    if out and _has(conn, "cc_application_use_minutes"):
        for aid, verdict, c in conn.execute(
                """SELECT application_id, verdict, SUM(count) FROM cc_application_use_minutes
                   WHERE application_id = ANY(%s) AND minute >= %s GROUP BY 1, 2""", (sorted(out), since)).fetchall():
            if aid in out and verdict in ("allow", "deny", "would_deny"):
                out[aid][verdict] = _n(c)
    return out


# -------------------------------------------------------------------------------------------------------- composition
def _people_withheld(ws_rows: list) -> bool:
    """True when the group's person-granular numbers must not be shown: an aggregate-only workspace is in it and the
    group's members are fewer than the largest floor (privacy_stage / group_floor_wire)."""
    floors = [int(w["floor"]) for w in ws_rows if w.get("floor")]
    if not floors:
        return False
    return sum(w["members"] for w in ws_rows) < max(max(floors), 2)


def _app_fact(a: dict) -> dict:
    return {"id": a["id"], "active": a["active"], "ever_run": a["ever_run"], "heartbeat_age_s": a["heartbeat_age_s"],
            "last_run_age_s": a["last_run_age_s"], "config_drift": a["config_drift"], "would_deny": a["would_deny"]}


def facts_for(ws_rows: list, app_rows: list, *, level: str, budget: bool = True, conformance: bool = False) -> tuple:
    """(Rust facts, person-level block) for a group of workspaces and applications."""
    withheld = _people_withheld(ws_rows)
    facts: dict = {}
    if ws_rows:
        limits = [w["limit_micros"] for w in ws_rows if w["limit_micros"]]
        if budget:
            facts["budget"] = {"spent_micros": sum(w["spent_micros"] for w in ws_rows),
                               "limit_micros": sum(limits) if limits else None,
                               **({"forecast_micros": sum(w["forecast_micros"] or 0 for w in ws_rows if w["limit_micros"])}
                                  if limits else {})}
        facts["runs"] = {"total": sum(w["runs"] for w in ws_rows), "failed": sum(w["failed"] for w in ws_rows)}
        facts["evaluation"] = {"runs": sum(w["eval_runs"] for w in ws_rows), "failed": sum(w["eval_failed"] for w in ws_rows)}
        qs = [w["quality"] for w in ws_rows if w.get("quality")]
        if qs:
            facts["evaluation"]["quality"] = {"measured": sum(q["measured"] for q in qs), "items": [i for q in qs for i in q["items"]][:400]}
        facts["privacy"] = {"pending_reident": sum(w["pending_reident"] for w in ws_rows),
                            "mode_changes": sum(w["mode_changes"] for w in ws_rows)}
        if not withheld:
            facts["identity"] = {"expiring_tokens": sum(w["expiring_tokens"] for w in ws_rows),
                                 "disabled_identities": sum(w["disabled"] for w in ws_rows)}
        facts["policy"] = {"would_deny": sum(a["would_deny"] for a in app_rows),
                           "denied": sum(w["denied"] for w in ws_rows) + sum(a["deny"] for a in app_rows)}
    else:
        facts["policy"] = {"would_deny": sum(a["would_deny"] for a in app_rows), "denied": sum(a["deny"] for a in app_rows)}
    facts["applications"] = [_app_fact(a) for a in app_rows][:2000]
    facts["agents"] = {"expected": sum(a["agents_expected"] for a in app_rows),
                       "connected": sum(min(a["agents_connected"], a["agents_expected"]) for a in app_rows)}
    if conformance:
        facts["conformance"] = {"deviating": sum(1 for a in app_rows if a["config_drift"] > 0),
                                "would_deny": sum(1 for a in app_rows if a["would_deny"] > 0)}
    people = ({"members": None, "disabled_identities": None, "expiring_tokens": None, "withheld": "aggregate_only"}
              if withheld else
              {"members": sum(w["members"] for w in ws_rows), "disabled_identities": sum(w["disabled"] for w in ws_rows),
               "expiring_tokens": sum(w["expiring_tokens"] for w in ws_rows), "withheld": None})
    return facts, people


def verdict(level: str, kind: str, ident: str, facts: dict, as_of: int, now: Optional[float] = None,
            thresholds: Optional[dict] = None) -> dict:
    return _core("rollup_evaluate", {"level": level, "now": int(time.time() if now is None else now), "as_of": as_of,
                                      "subject": {"kind": kind, "id": ident}, "facts": facts,
                                      **({"thresholds": thresholds} if thresholds else {})})


def _figures(ws_rows: list, app_rows: list) -> dict:
    limits = [w["limit_micros"] for w in ws_rows if w["limit_micros"]]
    runs = sum(w["runs"] for w in ws_rows)
    return {"spent_micros": sum(w["spent_micros"] for w in ws_rows),
            "metered_micros": sum(w.get("metered_micros", 0) for w in ws_rows), "limit_micros": sum(limits) if limits else None,
            "forecast_micros": sum(w["forecast_micros"] or 0 for w in ws_rows if w["limit_micros"]) if limits else None,
            "runs": runs, "failed_runs": sum(w["failed"] for w in ws_rows),
            "denied": sum(w["denied"] for w in ws_rows) + sum(a["deny"] for a in app_rows),
            "would_deny": sum(a["would_deny"] for a in app_rows),
            "eval_runs": sum(w["eval_runs"] for w in ws_rows), "eval_failed": sum(w["eval_failed"] for w in ws_rows),
            "pending_reident": sum(w["pending_reident"] for w in ws_rows),
            "applications": len(app_rows), "proxy_applications": sum(1 for a in app_rows if a["integration_mode"] in ("proxy", "both")),
            "proxy_application_runs": sum(a["runs"] for a in app_rows if a["integration_mode"] in ("proxy", "both")),
            "agents_expected": sum(a["agents_expected"] for a in app_rows),
            "agents_connected": sum(min(a["agents_connected"], a["agents_expected"]) for a in app_rows),
            "definitions": metric_defs.definitions("runs", "failed_runs", "blocked", "spend", "budget_metered")}


def _summary(v: dict) -> dict:
    return {k: v[k] for k in ("status", "reason", "explanation", "freshness", "facts_age_s", "as_of")}


def _states(v: dict) -> dict:
    out: dict = {}
    for a in v.get("applications") or ():
        out[a["state"]] = out.get(a["state"], 0) + 1
    return out


def _view(level: str, kind: str, ident: str, ws_rows: list, app_rows: list, g: dict, now: Optional[float],
          conformance: bool = False) -> dict:
    facts, people = facts_for(ws_rows, app_rows, level=level, conformance=conformance)
    v = verdict(level, kind, ident, facts, g["as_of"], now)
    return {"level": level, "id": ident, **_summary(v), "window": g["window"], "period": g["period"],
            "signals": v["signals"], "not_reported": v["not_reported"], "alerts": v["alerts"],
            "application_states": _states(v), "figures": _figures(ws_rows, app_rows), "people": people,
            "_apps": {a["id"]: a for a in v.get("applications") or ()}}


def _child(level: str, kind: str, ident: str, name: str, ws_rows: list, app_rows: list, g: dict,
           now: Optional[float], href: str) -> dict:
    facts, people = facts_for(ws_rows, app_rows, level=level)
    v = verdict(level, kind, ident, facts, g["as_of"], now)
    return {"id": ident, "name": name, **_summary(v), "figures": _figures(ws_rows, app_rows), "people": people,
            "application_states": _states(v), "drill": href, "_alerts": v["alerts"]}


def _privacy_modes(ws_rows: list) -> dict:
    out: dict = {}
    for w in ws_rows:
        out[w["mode"]] = out.get(w["mode"], 0) + 1
    return out


def _finish(view: dict) -> dict:
    """Drop internals; the view's alert feed is its own alerts plus its children's (deduplicated, most severe first)."""
    view.pop("_apps", None)
    extra = []
    for key in ("departments", "workspaces"):
        for child in view.get(key) or ():
            extra.extend(child.pop("_alerts", None) or ())
    view["alerts"] = alerts_from({**view, "alerts": [*view.get("alerts", []), *extra]})
    return view


def org_view(conn: Any, scope: dict, g: dict, now: Optional[float] = None, org_id: str = "org_default") -> dict:
    ws_rows = [g["workspaces"][w] for w in scope["workspace_ids"] if w in g["workspaces"]]
    app_rows = [g["applications"][a] for a in scope["application_ids"] if a in g["applications"]]
    view = _view("org", "org", org_id, ws_rows, app_rows, g, now)
    deps: dict = {}
    if not scope.get("local"):
        names = dict(conn.execute("SELECT department_id, name FROM cc_departments WHERE department_id = ANY(%s)",
                                  (scope["department_ids"],)).fetchall()) if scope["department_ids"] else {}
        for d in scope["department_ids"]:
            dws = [w for w in ws_rows if w["department_id"] == d]
            ids = {w["id"] for w in dws}
            deps[d] = _child("department", "department", d, names.get(d, d), dws,
                             [a for a in app_rows if a["workspace_id"] in ids], g, now,
                             f"/api/monitor/departments/{d}")
    view["departments"] = sorted(deps.values(), key=lambda r: r["name"])[:MAX_LIST]
    view["workspaces"] = [_child("workspace", "workspace", w["id"], w["name"], [w],
                                 [a for a in app_rows if a["workspace_id"] == w["id"]], g, now,
                                 f"/api/monitor/workspaces/{w['id']}") for w in ws_rows][:MAX_LIST]
    view["privacy_modes"] = _privacy_modes(ws_rows)
    view["local"] = bool(scope.get("local"))
    return _finish(view)


def department_view(conn: Any, scope: dict, department_id: str, g: dict, now: Optional[float] = None) -> dict:
    ws_rows = [g["workspaces"][w] for w in scope["workspace_ids"]
               if w in g["workspaces"] and g["workspaces"][w]["department_id"] == department_id]
    ids = {w["id"] for w in ws_rows}
    app_rows = [g["applications"][a] for a in scope["application_ids"]
                if a in g["applications"] and g["applications"][a]["workspace_id"] in ids]
    view = _view("department", "department", department_id, ws_rows, app_rows, g, now, conformance=True)
    apps = view["_apps"]
    view["workspaces"] = [_child("workspace", "workspace", w["id"], w["name"], [w],
                                 [a for a in app_rows if a["workspace_id"] == w["id"]], g, now,
                                 f"/api/monitor/workspaces/{w['id']}") for w in ws_rows][:MAX_LIST]
    view["onboarding_queue"] = [{"id": a["id"], "name": a["name"], "workspace_id": a["workspace_id"],
                                 "state": apps.get(a["id"], {}).get("state", "unknown"),
                                 "drill": f"/api/monitor/applications/{a['id']}"}
                                for a in app_rows if apps.get(a["id"], {}).get("state") in ("awaiting_connection", "connected")][:MAX_LIST]
    view["conformance"] = [{"id": a["id"], "name": a["name"], "workspace_id": a["workspace_id"],
                            "config_drift": a["config_drift"], "would_deny": a["would_deny"],
                            "drill": f"/api/monitor/applications/{a['id']}"}
                           for a in app_rows if a["config_drift"] > 0 or a["would_deny"] > 0][:MAX_LIST]
    view["privacy_modes"] = _privacy_modes(ws_rows)
    return _finish(view)


def workspace_view(conn: Any, scope: dict, workspace_id: str, g: dict, now: Optional[float] = None) -> dict:
    w = g["workspaces"][workspace_id]
    app_rows = [g["applications"][a] for a in scope["application_ids"]
                if a in g["applications"] and g["applications"][a]["workspace_id"] == workspace_id]
    view = _view("workspace", "workspace", workspace_id, [w], app_rows, g, now)
    apps = view["_apps"]
    view["name"] = w["name"]
    view["department_id"] = w["department_id"]
    view["privacy_mode"] = w["mode"]
    view["applications"] = [{"id": a["id"], "name": a["name"], "environment": a["environment"],
                             "integration_mode": a["integration_mode"], **{k: apps.get(a["id"], {}).get(k) for k in ("state", "status", "reason")},
                             "runs": a["runs"], "would_deny": a["would_deny"], "agents_expected": a["agents_expected"],
                             "agents_connected": min(a["agents_connected"], a["agents_expected"]),
                             "drill": f"/api/monitor/applications/{a['id']}"} for a in app_rows][:MAX_LIST]
    return _finish(view)


def application_view(conn: Any, application_id: str, g: dict, now: Optional[float] = None) -> dict:
    a = g["applications"][application_id]
    v = verdict("application", "application", application_id,
                {"applications": [_app_fact(a)], "agents": {"expected": a["agents_expected"],
                 "connected": min(a["agents_connected"], a["agents_expected"])},
                 "policy": {"would_deny": a["would_deny"], "denied": a["deny"]}}, g["as_of"], now)
    state = (v.get("applications") or [{}])[0]
    tools = []
    if _has(conn, "cc_application_use_minutes"):
        since = datetime.fromtimestamp((time.time() if now is None else now) - WINDOW_S[g["window"]], tz=timezone.utc)
        for tool, verdict_, c in conn.execute(
                """SELECT tool, verdict, SUM(count) FROM cc_application_use_minutes WHERE application_id = %s AND minute >= %s
                   GROUP BY 1, 2 ORDER BY 3 DESC LIMIT %s""", (application_id, since, MAX_LIST)).fetchall():
            tools.append({"tool": tool, "verdict": verdict_, "count": _n(c)})
    return {"level": "application", "id": application_id, "name": a["name"], "workspace_id": a["workspace_id"],
            "environment": a["environment"], "integration_mode": a["integration_mode"], **_summary(v),
            "window": g["window"], "signals": v["signals"], "not_reported": v["not_reported"], "alerts": v["alerts"],
            "connection": {"state": state.get("state"), "status": state.get("status"), "reason": state.get("reason"),
                           "heartbeat_age_s": a["heartbeat_age_s"], "last_run_age_s": a["last_run_age_s"]},
            "config": {"version": a["config_version"], "drifting_instances": a["config_drift"]},
            "runs": {"window": a["runs"], "ever": a["ever_run"]},
            "use": {"allow": a["allow"], "deny": a["deny"], "would_deny": a["would_deny"], "tools": tools},
            "evaluation": None, "errors": None,
            "drill_up": f"/api/monitor/workspaces/{a['workspace_id']}"}


SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}


def alerts_from(view: dict, severity: Optional[str] = None) -> list:
    """The alert feed of a view and its children, most severe first, deduplicated."""
    seen, out = set(), []
    for a in view.get("alerts") or ():
        key = (a["rule"], a["subject"]["kind"], a["subject"]["id"], a["reason"])
        if key in seen or (severity and a["severity"] != severity):
            continue
        seen.add(key)
        out.append({**a, "as_of": view.get("as_of"), "freshness": view.get("freshness")})
    out.sort(key=lambda a: (SEVERITY_ORDER.get(a["severity"], 9), a["rule"], a["subject"]["id"]))
    return out[:MAX_LIST]


# ----------------------------------------------------------------------------------------------- Control Tower insights
TOP_N = 3


def _compression_saved(conn: Any, ids: list, since: datetime, now: float, local: bool) -> tuple:
    """(tokens saved, dollars saved) over the window, through the widget catalogue's SQL (`metric_sql`), so this tile and
    the widget read one definition. A local install reads every run; a shared one the runs of the scope's workspaces."""
    from context_compiler import metric_sql
    until = datetime.fromtimestamp(now + 60, tz=timezone.utc)
    params: dict = {"since": since, "until": until}
    if not local:
        params["scope_workspaces"] = [str(w) for w in ids]
    vals = []
    for key in ("tokens_saved", "compression_savings_usd"):
        rows = metric_sql.run(conn, metric_sql.plan(key, "none", {}, scoped=not local, org=not local), params)
        vals.append(rows[0]["value"] if rows else 0)
    return _n(vals[0]), float(vals[1] or 0)


def insights(conn: Any, workspace_ids: list, win: str, now: Optional[float] = None, local: bool = False) -> dict:
    """Existing facts the Control Tower explains its numbers with, over the scope's workspaces and the window: the top
    causes of failed runs (by client and model) and of denied calls (the runs they came from; denials carry no rule or
    tool name), and what compression saved. Aggregate and content-free: a client, a model, a count, a run id. Nothing is
    tracked for it."""
    now = time.time() if now is None else now
    since = datetime.fromtimestamp(now - WINDOW_S[win], tz=timezone.utc)
    ids = sorted(set(workspace_ids))[:5000]
    out: dict = {"window": win, "failed": [], "denied": [], "denied_total": 0, "denied_runs": 0,
                 "previous": {"runs": 0, "failed": 0, "denied": 0},
                 "savings": {"tokens_saved": 0, "usd_saved": 0.0, "input_tokens": 0, "runs": 0}}
    if not ids:
        return out
    scope = f"""FROM cc_runs r {_rw_join(local)}
               WHERE r.started_at >= %s AND r.parent_run_id IS NULL AND {_ws_of(local)} = ANY(%s)"""
    for client, model, n, errs in conn.execute(
            f"""SELECT COALESCE(NULLIF(r.client, ''), 'unknown'), COALESCE(NULLIF(r.model, ''), 'unknown'), COUNT(*),
                       COALESCE(SUM(r.errors), 0) {scope} AND r.errors > 0 GROUP BY 1, 2 ORDER BY 3 DESC, 4 DESC, 1, 2 LIMIT %s""",
            (since, ids, TOP_N)).fetchall():
        out["failed"].append({"client": str(client)[:32], "model": str(model)[:64], "runs": _n(n), "errors": _n(errs)})
    for rid, client, blocked in conn.execute(
            f"""SELECT r.run_id, COALESCE(NULLIF(r.client, ''), 'unknown'), r.blocked {scope} AND r.blocked > 0
                ORDER BY r.blocked DESC, r.run_id LIMIT %s""", (since, ids, TOP_N)).fetchall():
        out["denied"].append({"run_id": str(rid), "client": str(client)[:32], "denied": _n(blocked)})
    total, runs = conn.execute(f"SELECT COALESCE(SUM(r.blocked), 0), COUNT(*) FILTER (WHERE r.blocked > 0) {scope}",
                               (since, ids)).fetchone()
    out["denied_total"], out["denied_runs"] = _n(total), _n(runs)
    inp, n = conn.execute(
        f"""SELECT COALESCE(SUM(r.input_tokens + r.cache_read_tokens + r.cache_write_tokens), 0), COUNT(*) {scope}""",
        (since, ids)).fetchone()
    before = datetime.fromtimestamp(now - 2 * WINDOW_S[win], tz=timezone.utc)
    # The previous window is measured with the SAME definitions as the current figures of `gather` (shared, cc_observe::
    # metric_defs): top-level runs that started in it; failed = the run or one of its sub-agents errored; denied = the
    # blocked calls of the whole family. (It used to count the root run's own row only, so a delta compared a family
    # figure with a root-only one.)
    root_at = metric_defs.anchor_column("runs")
    runs0, failed0, denied0 = conn.execute(
        f"""SELECT COUNT(*) FILTER (WHERE r.parent_run_id IS NULL), COUNT(DISTINCT t.run_id) FILTER (WHERE r.errors > 0),
                  COALESCE(SUM(r.blocked), 0)
           FROM cc_runs r
           JOIN cc_runs t ON t.run_id = COALESCE(r.parent_run_id, r.run_id) AND t.parent_run_id IS NULL
           {_rw_join(local).replace("rw.run_id = r.run_id", "rw.run_id = t.run_id")}
           WHERE t.{root_at} >= %s AND t.{root_at} < %s AND {_ws_of(local)} = ANY(%s)""",
        (before, since, ids)).fetchone()
    out["previous"] = {"runs": _n(runs0), "failed": _n(failed0), "denied": _n(denied0)}
    # Saved by compression = the per-request facts of the window (cc_observe::metric_defs `tokens_saved` and
    # `compression_savings_usd`), the figure the Overview, the Cost page and the widget show; not the run counters.
    tokens, usd = _compression_saved(conn, ids, since, now, local)
    out["savings"] = {"tokens_saved": tokens, "usd_saved": round(usd, 4), "input_tokens": _n(inp), "runs": _n(n)}
    return out
