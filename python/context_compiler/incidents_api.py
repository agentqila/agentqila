"""Incident routes (plan 2026-11-05, Part 2, slice I-4). Registered by dashboard/server.py with one call
(register_routes); every route is in ROUTE_PERMISSIONS (`read` for lists, `write` for acknowledge and resolve: an
operational change, like a run stop) and ROUTE_SCOPES (`org`: the detector watches install-wide aggregates, so its
incidents are the organisation's, not one workspace's).

- `GET /api/incidents` (status, severity, series, since, limit): the list, unresolved first.
- `GET /api/incidents/summary`: counts for the sidebar badge, and `show_badge` (true only when the detector is on and
  has enough history for at least one series).
- `GET /api/incidents/{id}`: the incident with its events, linked runs, anomalies and "what changed" (the observed
  value against the baseline median and MAD, and the window).
- `POST /api/incidents/{id}/acknowledge` and `/resolve`: audit-logged before the change; the Rust lifecycle decides
  whether the step is legal (409 `illegal_transition` otherwise).
- `GET /api/anomaly/detections`: the raw detections (the older `/api/anomalies` is the per-packet telemetry feed).
- `GET /api/anomaly/status`: detector on or off, last tick, history per series, series with too little history, and
  how to turn it on. Honest when the detector is off: it says so and says why the lists are empty.

- `POST /api/incidents/{id}/assign` (`write`): give an incident an owner (a user or a group of this install, checked against
  the principals tables) or clear it; audit-logged first; the event log gets an append-only `assigned`. `GET
  /api/incidents/owners` (`write`) lists the people and groups the picker offers.
- Expectations ("this is expected"; `config`, because an expectation is a standing rule that keeps detections of one
  series out of the incident list for up to 180 days: it changes what the detector reports, like the other detector and
  alert settings, while acknowledge, resolve and assign stay `write`): `POST /api/incidents/{id}/expect` creates one
  (and resolves that incident), `GET /api/incidents/{id}/expect/preview` (`read`) says what it would have suppressed over
  the last 30 days (Rust replay over the stored history; when that cannot be computed the create needs the typed
  confirmation `EXPECTED`), `GET /api/expectations` (`read`) is the review list, `POST /api/expectations/{id}/revoke`
  and `/renew` change one. Reason required on each; audit row first, strictly, like acknowledge.

Content-free: numbers, times, series ids, actor names. The explanation texts come from the Rust core.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import anomaly_tick, baseline, expectation_store as ex, incident_store as st

logger = logging.getLogger("context_compiler.incidents_api")

ROUTES = (
    ("GET", "/api/incidents"), ("GET", "/api/incidents/summary"), ("GET", "/api/incidents/{incident_id}"),
    ("POST", "/api/incidents/{incident_id}/acknowledge"), ("POST", "/api/incidents/{incident_id}/resolve"),
    ("GET", "/api/anomaly/detections"), ("GET", "/api/anomaly/status"),
    ("GET", "/api/incidents/owners"), ("POST", "/api/incidents/{incident_id}/assign"),
    ("POST", "/api/incidents/{incident_id}/expect"), ("GET", "/api/incidents/{incident_id}/expect/preview"),
    ("GET", "/api/expectations"), ("POST", "/api/expectations/{expectation_id}/revoke"),
    ("POST", "/api/expectations/{expectation_id}/renew"),
)
HISTORY_TTL_S = 60.0
CONFIRM_TEXT = "EXPECTED"  # typed to create an expectation whose effect over the last 30 days cannot be computed


def _err(code: int, msg: str) -> JSONResponse:
    return JSONResponse({"error": msg}, status_code=code)


def why_not_running(on: bool, core: str, ticker: Any, tick: dict, has_history: bool) -> Optional[str]:
    """One sentence on why the detector is not producing results, or None when it is running and watching."""
    if core != "available":
        return "The baseline core is not available in this build, so the detector cannot run."
    if not on:
        return "The detector is switched off."
    if ticker is None:
        return "The detector is on, but its checker did not start (policy excludes it, or the database is read-only)."
    if tick.get("last_error"):
        return f"The last check failed ({tick['last_error']}); it retries on the next cycle."
    if not has_history:
        return "Not enough history yet: no measure has the days of data it needs."
    return None


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Callable[..., Any]] = None,
                    env: Any = None, clock: Callable[[], float] = time.time) -> None:
    """`audit(actor, action, resource_id, request, detail)` is the dashboard's strict audit writer (raises when the
    row cannot be written). `env` and `clock` are injectable for tests."""
    environment = env  # None: the live effective settings (environment ceiling, admin value, default)
    cache: dict = {"at": 0.0, "history": None}

    def _actor(request: Request) -> str:
        u = getattr(request.state, "user", None) or {}
        return str(u.get("sub") or "unknown") if isinstance(u, dict) else "unknown"

    def _visible(request: Request) -> list:
        """The workspaces this read covers: the department or org set of a view level (X-CC-Level, decided by the guard from the
        Rust view_scopes row of `incidents`), else the request's own workspace (X-CC-Workspace, default ws_default)."""
        from context_compiler import view_level
        from context_compiler.dashboard.scope import request_workspace
        f = view_level.current_set()
        if f is not None:
            return [str(w) for w in f["workspaces"]]
        return [request_workspace(request.headers)]

    def db_ok() -> Any:
        db = get_db()
        return db if db is not None and hasattr(db, "_pool") else None

    def ticker_state() -> dict:
        t = getattr(app.state, "anomaly_ticker", None)
        return t.state() if t is not None else {}

    def history(db: Any) -> dict:
        now = clock()
        if cache["history"] is not None and now - cache["at"] < HISTORY_TTL_S:
            return cache["history"]
        with db._pool.connection() as conn:
            try:
                h = anomaly_tick.history_days(conn, now)
            finally:
                conn.rollback()
        cache.update(at=now, history=h)
        return h

    def detector(db: Any) -> dict:
        """On/off, history per series and what to say about it."""
        on = anomaly_tick.enabled(environment)
        h = history(db) if db is not None else {}
        enough = sorted(k for k, v in h.items() if v["enough"])
        short = [{"series": k, **v} for k, v in h.items() if not v["enough"]]
        titles = {s["id"]: s["title"] for s in baseline.catalogue()} if baseline.status() == "available" else {}
        for s in short:
            s["title"] = titles.get(s["series"], s["series"])
        return {"on": on, "interval_s": anomaly_tick.interval_s(environment), "history": h, "watching": enough,
                "too_little_history": short, "has_history": bool(enough),
                "why_not_running": why_not_running(on, baseline.status(), getattr(app.state, "anomaly_ticker", None),
                                                   ticker_state(), bool(enough))}

    @app.get("/api/incidents/summary")
    async def incidents_summary(request: Request):
        db = db_ok()
        if db is None:
            return {"db": False, "detector_on": False, "has_history": False, "show_badge": False, "unresolved": 0,
                    "open": 0, "acknowledged": 0, "resolved": 0, "by_severity": {}}

        visible = _visible(request)

        def build() -> dict:
            det = detector(db)
            try:
                with db._pool.connection() as conn:
                    counts = st.summary(conn, visible)
            except Exception as e:  # noqa: BLE001 - the tables may not exist yet (the detector never ran)
                logger.debug("incident summary: %s", type(e).__name__)
                counts = {"open": 0, "acknowledged": 0, "resolved": 0, "unresolved": 0, "by_severity": {}}
            try:
                with db._pool.connection() as conn:
                    live = ex.list_expectations(conn)
                counts["expectations_in_force"] = len(live)
                counts["expectations_review"] = sum(1 for e in live if e.get("needs_review"))
            except Exception as e:  # noqa: BLE001
                logger.debug("expectation summary: %s", type(e).__name__)
            return {"db": True, "detector_on": det["on"], "has_history": det["has_history"],
                    "show_badge": bool(det["on"] and det["has_history"]), **counts}
        return await run_in_threadpool(build)

    @app.get("/api/incidents")
    async def incidents_list(request: Request, status: str = "", severity: str = "", series: str = "", since: float = 0.0,
                             limit: int = 200, owner: str = ""):
        if status and status not in st.STATUSES:
            return _err(422, "unknown status")
        if owner not in ("", "me", "unassigned"):
            return _err(422, "unknown owner filter")
        if severity and severity not in st.SEVERITIES:
            return _err(422, "unknown severity")
        db = db_ok()
        if db is None:
            return {"incidents": [], "db": False}

        visible = _visible(request)

        def build() -> dict:
            try:
                with db._pool.connection() as conn:
                    rows = st.list_incidents(conn, status or None, severity or None, series or None, since or None, limit,
                                             assigned_to=_actor(request) if owner == "me" else None, unassigned=owner == "unassigned",
                                             workspaces=visible)
            except Exception as e:  # noqa: BLE001
                logger.debug("incident list: %s", type(e).__name__)
                rows = []
            return {"incidents": rows, "db": True}
        return await run_in_threadpool(build)

    @app.get("/api/incidents/owners")
    async def incidents_owners():
        """The people and groups an incident can be assigned to: the organisation's active users and groups. Names and ids only."""
        db = db_ok()
        if db is None:
            return {"owners": [], "db": False}

        def build() -> dict:
            try:
                with db._pool.connection() as conn:
                    rows = conn.execute(
                        """SELECT p.principal_id, p.kind, p.display_name FROM cc_principals p
                           WHERE p.status = 'active' AND p.kind IN ('user', 'group')
                           ORDER BY p.kind, p.display_name, p.principal_id LIMIT 500""").fetchall()
                    conn.rollback()
                return {"owners": [{"id": r[0], "kind": r[1], "name": r[2] or r[0]} for r in rows], "db": True}
            except Exception as e:  # noqa: BLE001
                logger.debug("incident owners: %s", type(e).__name__)
                return {"owners": [], "db": True, "error": "unavailable"}
        return await run_in_threadpool(build)

    @app.get("/api/incidents/{incident_id}")
    async def incident_get(incident_id: int):
        db = db_ok()
        if db is None:
            return _err(404, "incident not found")

        def build() -> Optional[dict]:
            try:
                with db._pool.connection() as conn:
                    return st.get_incident(conn, incident_id, workspaces=[st.ANY_WORKSPACE])  # by id: the guard already limited the caller to org readers
            except Exception as e:  # noqa: BLE001
                logger.debug("incident get: %s", type(e).__name__)
                return None
        got = await run_in_threadpool(build)
        return got if got is not None else _err(404, "incident not found")

    async def _change(incident_id: int, request: Request, to: str, action: str):
        db = db_ok()
        if db is None or getattr(db, "read_only", False):
            return _err(403, "dashboard is read-only")
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        note = str(body.get("note", ""))[:500] if isinstance(body, dict) else ""
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown") if isinstance(u, dict) else "unknown"
        if audit is not None:
            try:
                await audit(actor, action, f"INC-{incident_id}", request, note[:200])
            except Exception:  # noqa: BLE001
                return _err(503, "audit unavailable; the incident was not changed")

        def write() -> Any:
            with db._pool.connection() as conn:
                try:
                    return st.transition(conn, incident_id, to, actor, note)
                except Exception:
                    conn.rollback()
                    raise
        try:
            got = await run_in_threadpool(write)
        except st.IncidentError as e:
            return _err(404 if e.code == "not_found" else 409, e.code)
        except Exception as e:  # noqa: BLE001
            logger.warning("incident %s failed: %s", to, type(e).__name__)
            return _err(503, "incident store unavailable")
        return {"ok": True, "incident": got}

    @app.post("/api/incidents/{incident_id}/acknowledge")
    async def incident_acknowledge(incident_id: int, request: Request):
        return await _change(incident_id, request, "acknowledged", "incident_acknowledge")

    @app.post("/api/incidents/{incident_id}/resolve")
    async def incident_resolve(incident_id: int, request: Request):
        return await _change(incident_id, request, "resolved", "incident_resolve")

    # --- owners ------------------------------------------------------------------------------------------------------

    async def _body(request: Request) -> dict:
        try:
            b = await request.json()
        except Exception:  # noqa: BLE001
            return {}
        return b if isinstance(b, dict) else {}

    async def _audited(request: Request, actor: str, action: str, resource: str, detail: str):
        """Strict audit-before-change: None when written, else the 503 answer (nothing was changed)."""
        if audit is None:
            return None
        try:
            await audit(actor, action, resource, request, detail[:500])
        except Exception:  # noqa: BLE001
            return _err(503, "audit unavailable; nothing was changed")
        return None

    def _writable() -> Any:
        db = db_ok()
        return db if db is not None and not getattr(db, "read_only", False) else None

    @app.post("/api/incidents/{incident_id}/assign")
    async def incident_assign(incident_id: int, request: Request):
        db = _writable()
        if db is None:
            return _err(403, "dashboard is read-only")
        body = await _body(request)
        actor = _actor(request)
        owner_type = str(body.get("owner_type", ""))
        owner_id = str(body.get("owner_id", ""))
        if owner_type == "user" and owner_id == "me":
            owner_id = actor
        note = str(body.get("note", ""))[:500]
        bad = await _audited(request, actor, "incident_assign", f"INC-{incident_id}",
                                            f"{owner_type}:{owner_id}" + (f" - {note}" if note else ""))
        if bad is not None:
            return bad

        def write() -> Any:
            with db._pool.connection() as conn:
                try:
                    return st.assign(conn, incident_id, owner_type, owner_id, actor, note)
                except Exception:
                    conn.rollback()
                    raise
        try:
            got = await run_in_threadpool(write)
        except st.IncidentError as e:
            return _err({"not_found": 404, "illegal_transition": 409, "owner_not_found": 422}.get(e.code, 422), e.code)
        except Exception as e:  # noqa: BLE001
            logger.warning("incident assign failed: %s", type(e).__name__)
            return _err(503, "incident store unavailable")
        return {"ok": True, "incident": got}

    # --- expectations ------------------------------------------------------------------------------------------------

    _EXP_STATUS = {"incident_not_found": 404, "not_found": 404, "too_many": 409}

    def _exp_err(e: Exception):
        code = getattr(e, "code", "bad_request")
        return _err(_EXP_STATUS.get(code, 422), code)

    def _window_from_query(window_days: str, start_hour: Optional[int], end_hour: Optional[int]) -> Optional[dict]:
        if start_hour is None and end_hour is None and not window_days:
            return None
        days = [int(x) for x in window_days.split(",") if x.strip().isdigit()] if window_days else []
        return {"days": days, "start_hour": 0 if start_hour is None else start_hour, "end_hour": 24 if end_hour is None else end_hour}

    @app.get("/api/incidents/{incident_id}/expect/preview")
    async def expectation_preview(incident_id: int, days: Optional[int] = None, cap_factor: Optional[float] = None,
                                  cap_mode: Optional[str] = None, window_days: str = "", start_hour: Optional[int] = None,
                                  end_hour: Optional[int] = None):
        db = db_ok()
        if db is None:
            return _err(404, "incident not found")
        body = {"days": days, "cap_factor": cap_factor, "cap_mode": cap_mode, "reason": "preview",
                "window": _window_from_query(window_days, start_hour, end_hour)}

        def build() -> dict:
            with db._pool.connection() as conn:
                return ex.preview(conn, incident_id, body, int(clock()))
        try:
            return await run_in_threadpool(build)
        except ex.ExpectationError as e:
            return _exp_err(e)
        except Exception as e:  # noqa: BLE001
            logger.warning("expectation preview failed: %s", type(e).__name__)
            return _err(503, "preview unavailable")

    @app.post("/api/incidents/{incident_id}/expect")
    async def expectation_create(incident_id: int, request: Request):
        db = _writable()
        if db is None:
            return _err(403, "dashboard is read-only")
        body = await _body(request)
        actor = _actor(request)
        reason = str(body.get("reason", "")).strip()
        if not reason:
            return _err(422, "reason_required")
        now = int(clock())

        def check() -> dict:
            with db._pool.connection() as conn:
                return ex.preview(conn, incident_id, body, now)
        try:
            pv = await run_in_threadpool(check)
        except ex.ExpectationError as e:
            return _exp_err(e)
        except Exception as e:  # noqa: BLE001
            logger.warning("expectation preview failed: %s", type(e).__name__)
            return _err(503, "incident store unavailable")
        if not pv.get("computable") and str(body.get("confirm_text", "")) != CONFIRM_TEXT:
            return JSONResponse({"error": "preview_not_computable", "why": pv.get("why", ""), "confirm_text": CONFIRM_TEXT},
                                status_code=409)
        band = pv.get("band") or {}
        detail = (f"{band.get('series')}|{band.get('scope')} {band.get('side')} up to {band.get('limit'):.4g}, {band.get('days')} days"
                  f" - {reason[:200]}")
        bad = await _audited(request, actor, "incident_expect_create", f"INC-{incident_id}", detail)
        if bad is not None:
            return bad

        def write() -> Any:
            with db._pool.connection() as conn:
                return ex.create(conn, incident_id, body, actor, now)
        try:
            got = await run_in_threadpool(write)
        except ex.ExpectationError as e:
            return _exp_err(e)
        except Exception as e:  # noqa: BLE001
            logger.warning("expectation create failed: %s", type(e).__name__)
            return _err(503, "incident store unavailable")
        return {"ok": True, "expectation": got, "preview": {k: v for k, v in pv.items() if k != "band"}}

    @app.get("/api/expectations")
    async def expectations_list(include_ended: bool = False, limit: int = 200):
        db = db_ok()
        if db is None:
            return {"expectations": [], "db": False}

        def build() -> dict:
            try:
                with db._pool.connection() as conn:
                    rows = ex.list_expectations(conn, include_ended, int(clock()), limit)
            except Exception as e:  # noqa: BLE001
                logger.debug("expectation list: %s", type(e).__name__)
                return {"expectations": [], "db": True, "error": "unavailable"}
            titles = {x["id"]: (x["title"], x["unit"]) for x in baseline.catalogue()} if baseline.status() == "available" else {}
            for r in rows:
                r["series_title"], r["unit"] = titles.get(r["series"], (r["series"], ""))
            return {"expectations": rows, "db": True, "warn_days": 7, "core": baseline.status()}
        return await run_in_threadpool(build)

    async def _exp_change(expectation_id: int, request: Request, action: str):
        db = _writable()
        if db is None:
            return _err(403, "dashboard is read-only")
        body = await _body(request)
        actor = _actor(request)
        reason = str(body.get("reason", "")).strip()
        if not reason:
            return _err(422, "reason_required")
        days = body.get("days")
        if action == "renew" and not isinstance(days, int):
            return _err(422, "bad_days")
        bad = await _audited(request, actor, f"incident_expect_{'edit' if action == 'renew' else 'revoke'}", f"EXP-{expectation_id}",
                             (f"days={days} - " if action == "renew" else "") + reason[:200])
        if bad is not None:
            return bad

        def write() -> Any:
            with db._pool.connection() as conn:
                if action == "renew":
                    return ex.renew(conn, expectation_id, days, reason, actor, int(clock()))
                return ex.revoke(conn, expectation_id, reason, actor)
        try:
            got = await run_in_threadpool(write)
        except ex.ExpectationError as e:
            return _exp_err(e)
        except Exception as e:  # noqa: BLE001
            logger.warning("expectation %s failed: %s", action, type(e).__name__)
            return _err(503, "incident store unavailable")
        return {"ok": True, "expectation": got}

    @app.post("/api/expectations/{expectation_id}/revoke")
    async def expectation_revoke(expectation_id: int, request: Request):
        return await _exp_change(expectation_id, request, "revoke")

    @app.post("/api/expectations/{expectation_id}/renew")
    async def expectation_renew(expectation_id: int, request: Request):
        return await _exp_change(expectation_id, request, "renew")


    @app.get("/api/anomaly/detections")
    async def anomaly_detections(request: Request, series: str = "", since: float = 0.0, limit: int = 200):
        db = db_ok()
        if db is None:
            return {"anomalies": [], "db": False}
        visible = _visible(request)

        def build() -> dict:
            try:
                with db._pool.connection() as conn:
                    rows = st.list_anomalies(conn, series or None, since or None, limit, visible)
            except Exception as e:  # noqa: BLE001
                logger.debug("anomaly list: %s", type(e).__name__)
                rows = []
            return {"anomalies": rows, "db": True}
        return await run_in_threadpool(build)

    @app.get("/api/anomaly/status")
    async def anomaly_status():
        db = db_ok()
        core = baseline.status()
        base = {"core": core, "replay": anomaly_tick.REPLAY_RESULT,
                "how_to_enable": "An organisation admin turns it on under Admin, Platform settings, Incident detector (no restart needed).",
                "needs": f"{anomaly_tick.MIN_HISTORY_DAYS} days of history per series (30 runs per group for cost per run)"}
        if db is None:
            on = anomaly_tick.enabled(environment)
            return {**base, "db": False, "on": on, "history": {}, "watching": [],
                    "too_little_history": [], "has_history": False, "tick": ticker_state(),
                    "why_not_running": why_not_running(on, core, getattr(app.state, "anomaly_ticker", None), {}, False)}

        def build() -> dict:
            try:
                det = detector(db)
            except Exception as e:  # noqa: BLE001
                logger.debug("anomaly status: %s", type(e).__name__)
                det = {"on": anomaly_tick.enabled(environment), "interval_s": anomaly_tick.interval_s(environment),
                       "history": {}, "watching": [], "too_little_history": [], "has_history": False}
            return {**base, "db": True, **det, "tick": ticker_state()}
        return await run_in_threadpool(build)


def start_ticker(app: Any, get_db: Callable[[], Any], env: Any = None) -> Optional[Any]:
    """Create the ticker (stored on `app.state.anomaly_ticker`) when the core is available and the database is writable.
    It is created whether or not the detector is on: it idles while off and picks up an admin change within seconds.
    The caller starts it at startup and stops it at shutdown."""
    environment = env
    app.state.anomaly_ticker = None
    from context_compiler import capabilities
    if capabilities.check_feature("anomaly-detector") is not None:  # excluded by policy: the thread is never created
        return None
    if baseline.status() != "available":
        return None
    db = get_db()
    if db is None or getattr(db, "read_only", False) or not hasattr(db, "incident_connection"):
        return None
    app.state.anomaly_ticker = anomaly_tick.AnomalyTicker(get_db, environment)
    return app.state.anomaly_ticker
