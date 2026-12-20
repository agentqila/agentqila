"""Monitoring routes (enterprise model D-E2): thin, plain `def` handlers (run in the threadpool: they block on the
database), registered by dashboard/server.py with one call.

Every route is aggregate and content-free. Scope is decided here, server-side, from `monitoring_scope.scope_for` (the
delegated-roles authority when installed, else the existing roles); the ids it returns are the scope predicate of
every query in `monitoring.gather`. An entity outside the caller's scope answers 404 (the same as one that does not
exist); the organization view without an org scope answers 403 `monitor_scope`.

Facts are cached single-flight with a TTL under a key that includes the level, the entity, the window and a digest of
the caller's scope ids, so two callers share a cached result only when they see exactly the same entities.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable, Optional

from context_compiler import catalog, monitoring, monitoring_scope, view_level
from context_compiler.catalog_api import _bad, _principal_dict
from starlette.requests import Request

FACTS_TTL_S = 15.0
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def _local_cached():
    """A single-flight TTL cache with the server's `_cached_single` shape: `(key, ttl, compute) -> (value, stale)`."""
    lock, cache, flights = threading.Lock(), {}, {}

    def cached(key: str, ttl: float, compute):
        with lock:
            hit = cache.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1], False
            flight = flights.setdefault(key, threading.Lock())
        with flight:
            with lock:
                hit = cache.get(key)
                if hit and time.monotonic() - hit[0] < ttl:
                    return hit[1], False
            value = compute()
            with lock:
                now = time.monotonic()
                for k in [k for k, v in cache.items() if now - v[0] >= ttl]:
                    del cache[k]
                cache[key] = (now, value)
            return value, False
    return cached


def register_routes(app: Any, get_db: Callable[[], Any], cached: Optional[Callable] = None) -> Any:
    from context_compiler import workspace_api
    h = workspace_api.register_routes(app, get_db, None, helpers_only=True)
    cached = cached or _local_cached()

    def scope_of(conn, request_headers=None) -> dict:
        p = _principal_dict()
        ws = None
        if request_headers is not None:
            raw = request_headers.get("x-cc-workspace")
            ws = raw.strip() if isinstance(raw, str) and raw.strip() else None
        return monitoring_scope.scope_for(conn, str(p.get("sub") or ""), str(p.get("role") or ""), ws,
                                          org_id=catalog.ORG_DEFAULT, local=h.mode() != "shared")

    def facts(conn, level: str, ident: str, scope: dict, win: str, ws_ids: list, app_ids: list) -> dict:
        key = f"monitor:{level}:{ident}:{win}:{monitoring_scope.cache_key(scope)}"
        value, stale = cached(key, FACTS_TTL_S, lambda: monitoring.gather(conn, ws_ids, app_ids, win, local=bool(scope.get("local"))))
        return {**value, "cache_stale": bool(stale)}

    def run(fn):
        out, error = h.read(fn)
        if error is not None:
            return error
        return out

    def guard(fn):
        def inner(conn):
            try:
                return fn(conn)
            except monitoring.MonitorError as e:
                code = str(e)
                return _bad(400 if code.startswith("invalid_") else 503, code)
        return inner

    @app.get("/api/monitor/options")
    def monitor_options():
        try:
            return monitoring.options()
        except monitoring.MonitorError as e:
            return _bad(503, str(e))

    def org(conn, scope, win):
        if scope["kind"] != "org":
            return _bad(403, "monitor_scope")
        g = facts(conn, "org", catalog.ORG_DEFAULT, scope, win, scope["workspace_ids"], scope["application_ids"])
        return {**monitoring.org_view(conn, scope, g, org_id=catalog.ORG_DEFAULT), "scope": scope["kind"],
                "cache_stale": g["cache_stale"]}

    def department(conn, scope, department_id, win):
        if scope.get("local") or not _ID.match(department_id or "") or (
                scope["kind"] != "org" and department_id not in scope["department_ids"]):
            return _bad(404, "department_not_found")
        if department_id not in scope["department_ids"]:
            return _bad(404, "department_not_found")
        ws_ids = [r[0] for r in conn.execute(
            "SELECT workspace_id FROM cc_workspace_departments WHERE department_id = %s AND workspace_id = ANY(%s)",
            (department_id, scope["workspace_ids"])).fetchall()]
        app_ids = [r[0] for r in conn.execute(
            "SELECT application_id FROM cc_applications WHERE workspace_id = ANY(%s) AND application_id = ANY(%s)",
            (ws_ids, scope["application_ids"])).fetchall()] if ws_ids else []
        g = facts(conn, "department", department_id, scope, win, ws_ids, app_ids)
        name = conn.execute("SELECT name FROM cc_departments WHERE department_id = %s", (department_id,)).fetchone()
        return {**monitoring.department_view(conn, {**scope, "workspace_ids": ws_ids, "application_ids": app_ids},
                                             department_id, g), "name": name[0] if name else department_id,
                "drill_up": "/api/monitor/org" if scope["kind"] == "org" else None, "cache_stale": g["cache_stale"]}

    def workspace(conn, scope, workspace_id, win):
        if workspace_id not in scope["workspace_ids"]:
            return _bad(404, "workspace_not_found")
        app_ids = [r[0] for r in conn.execute(
            "SELECT application_id FROM cc_applications WHERE workspace_id = %s AND application_id = ANY(%s)",
            (workspace_id, scope["application_ids"])).fetchall()]
        g = facts(conn, "workspace", workspace_id, scope, win, [workspace_id], app_ids)
        if workspace_id not in g["workspaces"]:
            return _bad(404, "workspace_not_found")
        view = monitoring.workspace_view(conn, {**scope, "application_ids": app_ids}, workspace_id, g)
        dep = view.get("department_id")
        view["drill_up"] = (f"/api/monitor/departments/{dep}" if dep and (scope["kind"] == "org" or dep in scope["department_ids"])
                            and not scope.get("local") else ("/api/monitor/org" if scope["kind"] == "org" else None))
        return {**view, "cache_stale": g["cache_stale"]}

    def application(conn, scope, application_id, win):
        if application_id not in scope["application_ids"]:
            return _bad(404, "application_not_found")
        g = facts(conn, "application", application_id, scope, win, [], [application_id])
        if application_id not in g["applications"]:
            return _bad(404, "application_not_found")
        view = monitoring.application_view(conn, application_id, g)
        if view["workspace_id"] not in scope["workspace_ids"]:
            view["drill_up"] = None
        return {**view, "cache_stale": g["cache_stale"]}

    def with_scope(request, fn):
        return run(guard(lambda conn: fn(conn, scope_of(conn, request.headers))))

    def with_level(request, level: str, ident: str, fn):
        """with_scope plus the view-level check (X-CC-Level, view levels D3/D8): with the header, the route's level must be
        the requested one and the person must hold it (and the named department or workspace): else 403 `level_not_allowed`,
        never the 404 of an entity out of scope. Without the header the route is exactly what it was."""
        def inner(conn, scope):
            req = view_level.parse_header(request.headers)
            if req is not None:
                facts = view_level.facts_from_monitor_scope(conn, scope)
                preview = getattr(request.state, "cc_view_as", None)  # view as: the previewed role's facts (Rust substitution)
                if preview:
                    try:
                        from context_compiler.view_scopes_api import preview_facts
                        facts = preview_facts(facts, preview)
                    except Exception:  # noqa: BLE001 - a role that cannot be derived holds no level
                        return _bad(403, "level_not_allowed")
                res = view_level.resolve("control-tower", facts, req["level"],
                                         req["department"] or (ident if level == "department" else ""),
                                         ident if level == "workspace" else "")
                sel = res.get("selected") or {}
                held = (ident in (sel.get("department_ids") or [])) if level == "department" else (
                    ident in (sel.get("workspace_ids") or []) if level == "workspace" else sel.get("level") == "org")
                if not res.get("ok") or res.get("denied") or req["level"] != level or not held:
                    return _bad(403, "level_not_allowed")
            return fn(conn, scope)
        return run(guard(lambda conn: inner(conn, scope_of(conn, request.headers))))

    @app.get("/api/monitor/org")
    def monitor_org(request: Request, window: str = "7d"):
        return with_level(request, "org", "", lambda c, s: org(c, s, monitoring.window(window)))

    @app.get("/api/monitor/insights")
    def monitor_insights(request: Request, window: str = "7d"):
        """Top failure and denial causes, compression savings and the latest access and settings changes, over the
        organization scope (the same scope as /api/monitor/org: anyone else is 403 monitor_scope)."""
        def answer(conn, scope):
            if scope["kind"] != "org":
                return _bad(403, "monitor_scope")
            win = monitoring.window(window)
            ws_ids = scope["workspace_ids"]
            key = f"monitor-insights:{win}:{monitoring_scope.cache_key(scope)}"
            value, _ = cached(key, FACTS_TTL_S, lambda: monitoring.insights(conn, ws_ids, win, local=bool(scope.get("local"))))
            try:
                from context_compiler import access_report
                rows = access_report.history(conn, orgs=[catalog.ORG_DEFAULT], limit=8)["rows"]
                changes = [{"id": r["id"], "when": r["when"], "actor": r["actor"], "action": r["action"],
                            "subject": r["subject"], "stage": r["stage"]} for r in rows]
            except Exception as e:  # noqa: BLE001 - the feed is optional: the rest still answers
                logging.getLogger(__name__).warning("changes feed not read: %s", type(e).__name__)
                conn.rollback()
                changes = []
            return {**value, "changes": changes}
        return with_scope(request, answer)

    @app.get("/api/monitor/departments/{department_id}")
    def monitor_department(department_id: str, request: Request, window: str = "7d"):
        return with_level(request, "department", department_id, lambda c, s: department(c, s, department_id, monitoring.window(window)))

    @app.get("/api/monitor/workspaces/{workspace_id}")
    def monitor_workspace(workspace_id: str, request: Request, window: str = "7d"):
        return with_level(request, "workspace", workspace_id, lambda c, s: workspace(c, s, workspace_id, monitoring.window(window)))

    @app.get("/api/monitor/applications/{application_id}")
    def monitor_application(application_id: str, request: Request, window: str = "7d"):
        return with_scope(request, lambda c, s: application(c, s, application_id, monitoring.window(window)))

    @app.get("/api/monitor/alerts")
    def monitor_alerts(request: Request, scope: str = "", since: str = "24h", severity: str = ""):
        def answer(conn, s):
            win = monitoring.window(since)
            if severity and severity not in monitoring.SEVERITY_ORDER:
                return _bad(400, "invalid_severity")
            kind, _, ident = (scope or ("org" if s["kind"] == "org" else "")).partition(":")
            if kind == "org":
                view = org(conn, s, win)
            elif kind == "department":
                view = department(conn, s, ident, win)
            elif kind == "workspace":
                view = workspace(conn, s, ident, win)
            elif kind == "application":
                view = application(conn, s, ident, win)
            elif not kind and s["workspace_ids"]:
                view = workspace(conn, s, s.get("selected_workspace") or s["workspace_ids"][0], win)
            else:
                return _bad(400, "invalid_scope") if kind else {"alerts": [], "scope": "none", "since": win}
            if not isinstance(view, dict):
                return view
            return {"alerts": monitoring.alerts_from(view, severity or None), "scope": f"{view['level']}:{view['id']}",
                    "since": win, "as_of": view.get("as_of"), "freshness": view.get("freshness")}
        return with_scope(request, answer)

    # Stored alert states (alert_jobs): the scheduled evaluator's episodes, filtered to the caller's monitoring scope.
    @app.get("/api/monitor/alert-states")
    def monitor_alert_states(request: Request, state: str = "", limit: int = 100):
        from context_compiler import alert_jobs
        if state and state not in ("open", "acknowledged", "resolved"):
            return _bad(400, "invalid_state")
        n = max(1, min(int(limit), 500))

        def answer(conn, s):
            if conn.execute("SELECT to_regclass('cc_monitor_alerts') IS NULL").fetchone()[0]:
                return {"alerts": [], "evaluated": False}
            return {"alerts": alert_jobs.list_states(conn, s, catalog.ORG_DEFAULT, state or None, n), "evaluated": True}
        return with_scope(request, answer)

    def alert_action(request: Request, key: str, action: str, body: Optional[dict]):
        from context_compiler import alert_jobs, delegation
        if not _ID.match(key or "") or len(key) != 64:
            return _bad(404, "alert_not_found")
        p = _principal_dict()
        version = (body or {}).get("expected_version")
        if version is not None and (not isinstance(version, int) or isinstance(version, bool)):
            return _bad(400, "invalid_version")
        db = get_db()
        if db is None:
            return _bad(503, "No database")
        try:
            with db._pool.connection() as conn:
                scope = scope_of(conn, request.headers)
                deps = delegation.delegated_scopes(conn, str(p.get("sub") or "")).get("department_admin") or []
                row, err = alert_jobs.act(conn, scope, catalog.ORG_DEFAULT, key, action, str(p.get("sub") or ""),
                                          str(p.get("role") or ""), deps, version)
                if err:
                    conn.rollback()
                    return _bad(*err)
                conn.commit()
                return {"alert": row}
        except Exception as e:  # noqa: BLE001
            logging.getLogger(__name__).warning("alert action failed: %s", type(e).__name__)
            return _bad(503, "alert_action_unavailable")

    @app.post("/api/monitor/alert-states/{key}/acknowledge")
    def monitor_alert_ack(key: str, request: Request, body: Optional[dict] = None):
        return alert_action(request, key, "acknowledge", body)

    @app.post("/api/monitor/alert-states/{key}/resolve")
    def monitor_alert_resolve(key: str, request: Request, body: Optional[dict] = None):
        return alert_action(request, key, "resolve", body)

    return h
