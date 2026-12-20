"""Widget dashboards over HTTP: dashboards per workspace (`dashboard_store`) and one query route that runs a widget.

Rust decides what a widget is (`widget_spec`, `cc_observe::widgets`) and what each metric means (`metric_defs`); this
module only builds SQL from those definitions (`metric_sql`), runs it inside one timeout wrapper and shapes the answer.
It never defines "run", "failed" or "spend" itself.

Query answer (`POST /api/widgets/query`): `{rows, as_of, window, metric, empty, error, ...}`. A failure is never an empty
body: a timeout or a failed query answers `error: {code, message}` with HTTP 200 (the page stays up, the widget shows
the error and a retry); a spec Rust refuses answers 422 with the messages; a workspace the caller cannot reach answers
403 and no rows. "Empty" (`empty: true`, `rows: []`) means the query ran and found nothing.

Scope: a normal query is one workspace (the request's `X-CC-Workspace`; local mode: the whole install). An org admin
may send `filter.scope: "org"` (no workspace header needed): the run set is every workspace the caller may see
(`monitoring_scope.scope_for`, the Control Tower's org roll-up scope) and the calls that belong to no run are part of it,
so totals equal the Control Tower roll-up plus the unattributed row, and the account Cost totals. Anyone else who sends it
is refused (403 `org_scope_needs_org_admin`)."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from context_compiler import dashboard_store as store
from context_compiler import metric_defs, metric_sql, widget_spec

logger = logging.getLogger("context_compiler.widgets_api")

#: One statement may run this long (ms) before it is cancelled and reported as a timeout.
STATEMENT_TIMEOUT_MS = 15_000
#: Cache lifetime of a widget answer (s); keyed by spec, window bucket and scope.
CACHE_TTL_S = 15
WINDOWS = {"24h": timedelta(hours=24), "7d": timedelta(days=7), "30d": timedelta(days=30), "90d": timedelta(days=90)}
#: `period`: the current UTC calendar month to date (the budget period; the same start as a pinned `month`).
PERIOD = "period"
MAX_SPAN = timedelta(days=400)
#: The global filter keys and the widget-filter dimension each narrows.
GLOBAL_FILTERS = ("workspace", "application", "agent")
RUN_SORT = {"cost_desc": "cost", "started_desc": "recent"}
MAX_BODY = 1_000_000


class Refused(Exception):
    """A query the caller may not make or that is invalid (status, payload)."""

    def __init__(self, status: int, payload: dict):
        super().__init__(payload.get("error"))
        self.status, self.payload = status, payload


def _iso(v: Any) -> Optional[datetime]:
    if not isinstance(v, str):
        return None
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def resolve_window(flt: dict, spec: dict, now: datetime) -> dict:
    """{since, until, previous_since, previous_until, period, pinned}: the widget's pinned month, else the filter's
    explicit since/until, else its named window (24h, 7d, 30d; default 7d). `until` reaches a minute past `now` so a
    row written while the query runs is not missed."""
    until = now + timedelta(minutes=1)
    if spec.get("window") == "month":
        since = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
        return {"since": since, "until": until, "period": since.strftime("%Y-%m"), "pinned": "month",
                "previous_since": None, "previous_until": None}
    s, u = _iso(flt.get("since")), _iso(flt.get("until"))
    if flt.get("since") is not None or flt.get("until") is not None:
        if s is None or u is None or not s < u or u - s > MAX_SPAN:
            raise Refused(422, {"error": "invalid_window", "message": "since and until must be ISO times, since before until, at most 400 days apart"})
        since, until = s, u
        span = u - s
    else:
        name = flt.get("window", "7d")
        if name == PERIOD:
            since = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
            return {"since": since, "until": until, "period": since.strftime("%Y-%m"), "pinned": None,
                    "previous_since": None, "previous_until": None}
        if name not in WINDOWS:
            raise Refused(422, {"error": "invalid_window", "message": "window must be 24h, 7d, 30d, 90d or period"})
        since = now - WINDOWS[name]
        span = WINDOWS[name]  # the previous window is as long as the named one (the Control Tower's insights measure it so)
    return {"since": since, "until": until, "period": until.strftime("%Y-%m"), "pinned": None,
            "previous_since": since - span, "previous_until": since}


def merged_filters(spec: dict, flt: dict, metric: dict) -> tuple:
    """(filters, ignored): the widget's own filter AND the global bar's, per dimension the metric can be filtered by.
    A global key the metric cannot be narrowed by is reported as ignored (never silently dropped)."""
    out = {d: list(v) for d, v in (spec.get("filter") or {}).items()}
    ignored = []
    for dim in GLOBAL_FILTERS:
        vals = flt.get(dim)
        if vals is None or vals == []:
            continue
        if not isinstance(vals, list) or not all(isinstance(x, str) and 0 < len(x) <= 128 for x in vals) or len(vals) > 50:
            raise Refused(422, {"error": "invalid_filter", "message": f"filter `{dim}` must be a list of up to 50 texts"})
        if dim not in metric["filters"]:
            ignored.append(dim)
            continue
        out[dim] = [x for x in vals if x in out[dim]] if dim in out else list(vals)
    return out, ignored


def _check_scope(f: Optional[dict], filters: dict) -> None:
    """Shared mode: a workspace filter may name only the caller's own workspace (the guard resolved it); at the org level
    any workspace of the caller's scope, or `unattributed` (the calls with no run)."""
    if f is None:
        return
    if f.get("workspaces") is not None:
        allowed = {*f["workspaces"], "unattributed"}
        for w in filters.get("workspace", ()):
            if w not in allowed:
                raise Refused(403, {"error": "workspace_not_in_scope", "message": "this widget names a workspace you cannot read"})
        return
    mine = f.get("workspace") or ""
    for w in filters.get("workspace", ()):
        if w != mine:
            raise Refused(403, {"error": "workspace_not_in_scope", "message": "this widget names a workspace you cannot read"})


def _params(win: dict, since, until, filters: dict, f: Optional[dict]) -> dict:
    p: dict = {"since": since, "until": until, "period": win["period"]}
    if f is not None:
        from context_compiler.catalog_store import run_set_params
        p.update(run_set_params(f))
    for dim, vals in filters.items():
        p[f"f_{dim}"] = list(vals)
    return p


def _error(code: str, message: str) -> dict:
    return {"code": code, "message": message}


def _run_metric(conn, metric: str, dimension: str, filters: dict, f: Optional[dict], win: dict, since, until,
                breakdown: Optional[str] = None) -> list:
    from context_compiler import spend as sp
    p = metric_sql.plan(metric, dimension, filters, f is not None, unpriced=sp.has_unpriced(conn), breakdown=breakdown,
                        org=bool(f and f.get("workspaces") is not None), org_wide=bool(f and f.get("org_wide")))
    return metric_sql.run(conn, p, _params(win, since, until, filters, f))


def _runs_table(db, spec: dict, win: dict, f: Optional[dict]) -> list:
    org = f is not None and f.get("workspaces") is not None
    rows = db.query_runs(win["since"], int(spec.get("limit", 10)), RUN_SORT[spec.get("sort", "cost_desc")],
                         namespaces=None if f is None or org else f.get("namespaces", []),
                         workspace="ws_default" if f is None else (f.get("workspace") or ""),
                         workspaces=list(f["workspaces"]) if org else None)
    return [dict(r) if isinstance(r, dict) else r for r in rows]


def _sub_filters(sub: dict, filters: dict) -> dict:
    return {d: v for d, v in filters.items() if d in sub["filters"]}


def _compute(db, spec: dict, flt: dict, f: Optional[dict], now: datetime) -> dict:
    """The answer for one validated widget spec. Raises Refused for an invalid window/filter or a scope refusal."""
    win = resolve_window(flt, spec, now)
    out: dict = {"as_of": now.isoformat(), "window": {"since": win["since"].isoformat(), "until": win["until"].isoformat(),
                                                      "pinned": win["pinned"]},
                 "error": None, "rows": [], "empty": True, "ignored_filters": []}
    if spec.get("source") == "runs":
        _check_scope(f, merged_filters({}, flt, {"filters": ["workspace", "application", "agent"]})[0])
        try:
            out["rows"] = _runs_table(db, spec, win, f)
        except Exception as e:  # noqa: BLE001 - reported, never blank
            return {**out, "empty": False, "error": _error("query_failed", "The runs could not be read."), "_exc": type(e).__name__}
        out["empty"] = not out["rows"]
        return out
    metric = metric_defs.definition(spec["metric"])
    filters, ignored = merged_filters(spec, flt, metric)
    _check_scope(f, filters)
    out["ignored_filters"] = ignored
    out["metric"] = {k: metric[k] for k in ("key", "label", "unit", "value_kind", "tooltip", "anchor", "includes_children")}
    dim, bd = spec.get("dimension", "none"), spec.get("breakdown")
    if db is None or not hasattr(db, "_pool"):
        return {**out, "empty": False, "error": _error("no_database", "No database is connected.")}
    import psycopg
    try:
        with db._pool.connection() as conn:
            try:
                conn.execute(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
                out["rows"] = _run_metric(conn, spec["metric"], dim, filters, f, win, win["since"], win["until"], bd)
                if spec.get("compare") == "previous_window" and win["previous_since"] is not None:
                    out["previous"] = _run_metric(conn, spec["metric"], dim, filters, f, win, win["previous_since"], win["previous_until"])
                subs = {}
                for key in spec.get("subs") or []:
                    sm = metric_defs.definition(key)
                    sf = _sub_filters(sm, filters)
                    rows = _run_metric(conn, key, "none", sf, f, win, win["since"], win["until"])
                    subs[key] = {"value": rows[0]["value"] if rows else None,
                                 "label": sm["label"], "unit": sm["unit"], "value_kind": sm["value_kind"],
                                 "ignored_filters": sorted(set(filters) - set(sm["filters"]))}
                    main = out["rows"][0]["value"] if dim == "none" and out["rows"] else None
                    # the sub as a share of the tile's number (3 failed of 20): only where it is a part of the same kind of
                    # thing (same unit) and so at most the whole; a pipeline-error count or a month's dollars is not a share
                    if subs[key]["value"] is not None and main and sm["unit"] == metric["unit"] and 0 <= subs[key]["value"] / main <= 1:
                        subs[key]["share_of_value"] = subs[key]["value"] / main
                    if spec.get("compare") == "previous_window" and win["previous_since"] is not None:
                        prev = _run_metric(conn, key, "none", sf, f, win, win["previous_since"], win["previous_until"])
                        subs[key]["previous"] = prev[0]["value"] if prev else None  # for the "+2 vs the previous window" text
                if subs:
                    out["subs"] = subs
                if spec.get("trend") and dim == "none":
                    bucket = "day" if win["until"] - win["since"] > timedelta(hours=48) else "hour"
                    if metric_defs.supported(spec["metric"], bucket):
                        out["trend"] = _run_metric(conn, spec["metric"], bucket, filters, f, win, win["since"], win["until"])
            finally:
                conn.rollback()
    except psycopg.errors.QueryCanceled:
        return {**out, "rows": [], "empty": False, "error": _error("timeout", f"The query took longer than {STATEMENT_TIMEOUT_MS // 1000} s and was stopped. Narrow the range or retry.")}
    except Exception as e:  # noqa: BLE001 - reported with a fixed message, detail only in the log
        logger.warning("widget query failed: %s", type(e).__name__)
        return {**out, "rows": [], "empty": False, "error": _error("query_failed", "The query failed. Retry; if it keeps failing, check the database.")}
    out["empty"] = not out["rows"] and not any(s["value"] is not None for s in out.get("subs", {}).values())
    return out


def spec_of(body: Any, page: Optional[str]) -> dict:
    """The validated, normalised widget of a query body, or Refused(422) with Rust's messages."""
    if not isinstance(body, dict) or not isinstance(body.get("spec"), dict):
        raise Refused(422, {"error": "invalid_widget", "message": "send {spec, filter}"})
    extra = sorted(set(body) - {"spec", "filter", "page"})
    if extra:
        raise Refused(422, {"error": "invalid_widget", "message": f"unknown key `{extra[0]}`"})
    r = widget_spec.validate_widget(body["spec"], page or body.get("page"))
    if not r["ok"]:
        raise Refused(422, {"error": "invalid_widget", "message": "; ".join(e["message"] for e in r["errors"][:5]), "errors": r["errors"]})
    return r["spec"]


def check_metric_capability(view: Optional[dict], spec: dict) -> None:
    """Role-based views: a widget's metric needs its capability (the core's `view_gate`). Refused(403)
    `capability_required` + the capability id when the caller's view is restricted and lacks it; nothing otherwise
    (no view: the flag is off or the person is not narrowed)."""
    if not view or not view.get("restricted"):
        return
    from context_compiler import role_view
    g = role_view.gate(view, method="POST", route="/api/widgets/query",
                       metric="@runs" if spec.get("source") == "runs" else str(spec.get("metric") or ""))
    if not g.get("allowed"):
        raise Refused(403, role_view.refusal_body(g))


def query(db, body: Any, f: Optional[dict] = None, now: Optional[datetime] = None, page: Optional[str] = None,
          cache: Optional[Callable] = None, view: Optional[dict] = None) -> tuple:
    """(status, payload) of one widget query. `f`: the caller's run set (shared mode) or None (local). `view`: the
    caller's role view when it is narrowed (role-based views), else None."""
    now = now or datetime.now(timezone.utc)
    try:
        spec = spec_of(body, page)
        check_metric_capability(view, spec)
        flt = body.get("filter") or {}
        if not isinstance(flt, dict):
            raise Refused(422, {"error": "invalid_filter", "message": "filter must be an object"})
        if flt.get("scope") not in (None, "org"):
            raise Refused(422, {"error": "invalid_filter", "message": "filter `scope` may only be \"org\""})
        # validate window and scope up front so a refusal is never cached
        resolve_window(flt, spec, now)
        if spec.get("source") != "runs":
            _check_scope(f, merged_filters(spec, flt, metric_defs.definition(spec["metric"]))[0])
        def compute():
            return _compute(db, spec, flt, f, now)
        if cache is not None and not flt.get("since") and not flt.get("until"):
            key = hashlib.sha256(json.dumps([spec, {k: flt.get(k) for k in ("window", "scope", *GLOBAL_FILTERS)}], sort_keys=True).encode()).hexdigest()[:24]
            bucket = int(now.timestamp() // 300)
            payload = cache("/api/widgets/query", {"h": key, "b": bucket}, CACHE_TTL_S, compute, f=f)
            if payload.get("error"):  # a failure is not remembered: the retry runs again
                payload = compute()
        else:
            payload = compute()
    except Refused as r:
        return r.status, r.payload
    payload.pop("_exc", None)
    return 200, payload


def to_csv(payload: dict) -> str:
    """A widget answer as CSV: key, series (when broken down), value; or the run rows' columns."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    rows = payload.get("rows") or []
    if rows and isinstance(rows[0], dict) and "value" not in rows[0]:
        cols = sorted({k for r in rows for k in r})
        w.writerow(cols)
        for r in rows:
            w.writerow([_cell(r.get(c)) for c in cols])
    else:
        series = any("series" in r for r in rows)
        w.writerow(["key", "series", "value"] if series else ["key", "value"])
        for r in rows:
            w.writerow([_cell(r["key"]), _cell(r.get("series")), r["value"]] if series else [_cell(r["key"]), r["value"]])
    return buf.getvalue()


def _cell(v: Any) -> str:
    """A CSV cell that a spreadsheet will not run as a formula."""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


# --- HTTP -----------------------------------------------------------------------------------------------------------

def register_routes(app, get_db, scoped_workspace, workspace_filter, cache=None):
    """Mount the dashboard and widget routes. `scoped_workspace(request, write=False)` -> (workspace, refusal | None)
    (the settings guard: local mode the default workspace, shared mode the caller's own, writes need workspace admin and
    `config`); `workspace_filter()` -> the caller's run set or None (local); `cache(route, query, ttl, compute, f=)` is
    the dashboard's read cache. Every store write is audited by the store itself (cc_audit_log, with the actor)."""
    from context_compiler.dashboard import access

    def actor_of() -> str:
        p = access.current_principal() or {}
        return str(p.get("sub") or p.get("username") or "local")

    def db_or_none():
        db = get_db()
        return db if db is not None and hasattr(db, "_pool") else None

    async def read(request: Request, op):
        ws, refused = scoped_workspace(request)
        if refused is not None:
            return refused
        db = db_or_none()
        if db is None:
            return JSONResponse({"error": "dashboards_unavailable", "message": "No database is connected."}, 503)
        return await _run(db, lambda conn: op(conn, ws), write=False)

    async def write(request: Request, action: str, op):
        ws, refused = scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        db = db_or_none()
        if db is None or getattr(db, "read_only", False):
            return JSONResponse({"error": "dashboards_unavailable", "message": "The dashboard store is read-only or not connected."}, 503)
        actor = actor_of()
        return await _run(db, lambda conn: op(conn, ws, actor), write=True)

    async def _run(db, call, write: bool):
        def go():
            with db._pool.connection() as conn:
                try:
                    conn.execute("SET LOCAL statement_timeout = 15000")
                    res = call(conn)
                    if write:
                        conn.commit()
                    return res
                except BaseException:
                    conn.rollback()
                    raise
                finally:
                    if not write:
                        conn.rollback()
        try:
            res = await run_in_threadpool(go)
        except store.DashboardError as e:
            return JSONResponse(e.payload(), e.status)
        except Exception as e:  # noqa: BLE001
            logger.warning("dashboard store call failed: %s", type(e).__name__)
            return JSONResponse({"error": "dashboards_unavailable", "message": "The dashboard store could not be read."}, 503)
        return JSONResponse(res, headers={"Cache-Control": "no-store"})

    async def json_body(request: Request):
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY:
                return None, JSONResponse({"error": "body_too_large", "message": "request body too large"}, 413)
        try:
            body = json.loads(bytes(raw) or b"{}")
        except (ValueError, RecursionError):
            return None, JSONResponse({"error": "invalid_json", "message": "invalid JSON body"}, 400)
        if not isinstance(body, dict):
            return None, JSONResponse({"error": "invalid_json", "message": "body must be a JSON object"}, 400)
        return body, None

    @app.get("/api/dashboards/schema")
    async def dashboards_schema():
        return JSONResponse(widget_spec.schema(), headers={"Cache-Control": "no-store"})

    @app.get("/api/dashboards")
    async def dashboards_list(request: Request, page: str = ""):
        return await read(request, lambda conn, ws: store.list_for_page(conn, ws, page))

    @app.get("/api/dashboards/{dashboard_id}")
    async def dashboards_get(request: Request, dashboard_id: str):
        return await read(request, lambda conn, ws: store.get(conn, ws, dashboard_id))

    @app.get("/api/dashboards/{dashboard_id}/export")
    async def dashboards_export(request: Request, dashboard_id: str):
        return await read(request, lambda conn, ws: store.export(conn, ws, dashboard_id))

    @app.post("/api/dashboards/import")
    async def dashboards_import(request: Request):
        body, err = await json_body(request)
        if err is not None:
            return err
        extra = sorted(set(body) - {"dashboard", "name"})
        if extra:
            return JSONResponse({"error": "invalid_import", "message": f"unknown key `{extra[0]}`"}, 422)
        return await write(request, "dashboard_import",
                           lambda conn, ws, actor: store.import_dashboard(conn, ws, body.get("dashboard"), actor, body.get("name")))

    @app.post("/api/dashboards")
    async def dashboards_create(request: Request):
        body, err = await json_body(request)
        if err is not None:
            return err
        extra = sorted(set(body) - {"page", "name", "from", "spec"})
        if extra:
            return JSONResponse({"error": "invalid_dashboard", "message": f"unknown key `{extra[0]}`"}, 422)
        return await write(request, "dashboard_create", lambda conn, ws, actor: store.create(
            conn, ws, str(body.get("page") or ""), body.get("name"), body.get("spec"), body.get("from"), actor))

    @app.put("/api/dashboards/{dashboard_id}")
    async def dashboards_save(request: Request, dashboard_id: str):
        body, err = await json_body(request)
        if err is not None:
            return err
        extra = sorted(set(body) - {"expected_version", "spec", "name", "acknowledge_original"})
        if extra:
            return JSONResponse({"error": "invalid_dashboard", "message": f"unknown key `{extra[0]}`"}, 422)
        return await write(request, "dashboard_save", lambda conn, ws, actor: store.save(
            conn, ws, dashboard_id, body.get("spec"), body.get("expected_version"), actor, body.get("name"),
            body.get("acknowledge_original", False)))

    @app.post("/api/dashboards/{dashboard_id}/my-copy")
    async def dashboards_my_copy(request: Request, dashboard_id: str):
        body, err = await json_body(request)
        if err is not None:
            return err
        if body:
            return JSONResponse({"error": "invalid_dashboard", "message": f"unknown key `{sorted(body)[0]}`"}, 422)
        return await write(request, "dashboard_my_copy", lambda conn, ws, actor: store.my_copy(conn, ws, dashboard_id, actor))

    @app.post("/api/dashboards/{dashboard_id}/adopt-original")
    async def dashboards_adopt_original(request: Request, dashboard_id: str):
        body, err = await json_body(request)
        if err is not None:
            return err
        extra = sorted(set(body) - {"expected_version"})
        if extra:
            return JSONResponse({"error": "invalid_dashboard", "message": f"unknown key `{extra[0]}`"}, 422)
        return await write(request, "dashboard_adopt_original", lambda conn, ws, actor: store.adopt_original(
            conn, ws, dashboard_id, body.get("expected_version"), actor))

    @app.delete("/api/dashboards/{dashboard_id}")
    async def dashboards_delete(request: Request, dashboard_id: str):
        def op(conn, ws, actor):
            store.delete(conn, ws, dashboard_id, actor)
            return {"deleted": dashboard_id}
        return await write(request, "dashboard_delete", op)

    @app.post("/api/dashboards/{dashboard_id}/default")
    async def dashboards_default(request: Request, dashboard_id: str):
        return await write(request, "dashboard_default", lambda conn, ws, actor: store.set_default(conn, ws, dashboard_id, actor))

    def org_scope(db):
        """(run set, refusal) of an org-level query: the caller must be an org admin; local mode has one install-wide
        scope (None); shared mode: every workspace of the caller's monitoring scope (the org roll-up's)."""
        from context_compiler import catalog, monitoring_scope
        from context_compiler.dashboard import permissions
        p = access.current_principal() or {}
        role = str(p.get("role") or "")
        if not permissions.org_admin(role):
            return None, JSONResponse({"error": "org_scope_needs_org_admin",
                                       "message": "an org-level widget needs an organization admin"}, 403)
        if workspace_filter() is None:  # local mode: no run filter, the whole install
            return None, None
        if db is None:
            return None, JSONResponse({"error": "dashboards_unavailable", "message": "No database is connected."}, 503)
        with db._pool.connection() as conn:
            try:
                scope = monitoring_scope.scope_for(conn, str(p.get("sub") or ""), role, None, org_id=catalog.ORG_DEFAULT)
            finally:
                conn.rollback()
        if scope["kind"] != "org":
            return None, JSONResponse({"error": "monitor_scope", "message": "your scope is not the whole organization"}, 403)
        return {"workspace": "", "namespaces": [], "org_wide": True, "workspaces": list(scope["workspace_ids"])}, None

    async def run_query(request: Request):
        body, err = await json_body(request)
        if err is not None:
            return None, err
        db = db_or_none()
        flt = body.get("filter")
        if isinstance(flt, dict) and flt.get("scope") == "org":  # no workspace header: the org level
            f, refused = await run_in_threadpool(lambda: org_scope(db))
            if refused is not None:
                return None, refused
        else:
            ws, refused = scoped_workspace(request)
            if refused is not None:
                return None, refused
            f = workspace_filter()
        view = getattr(request.state, "cc_role_view", None)
        status, payload = await run_in_threadpool(lambda: query(db, body, f, cache=cache, view=view))
        return (status, payload), None

    @app.post("/api/widgets/query")
    async def widgets_query(request: Request):
        res, err = await run_query(request)
        if err is not None:
            return err
        return JSONResponse(res[1], res[0], headers={"Cache-Control": "no-store"})

    @app.post("/api/widgets/query.csv")
    async def widgets_query_csv(request: Request):
        res, err = await run_query(request)
        if err is not None:
            return err
        status, payload = res
        if status != 200 or payload.get("error"):
            return JSONResponse(payload, status, headers={"Cache-Control": "no-store"})
        return Response(to_csv(payload), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="widget.csv"', "Cache-Control": "no-store"})
