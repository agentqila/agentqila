"""Routes of enforcement coverage (governance plan G-D): `/api/governance/coverage`, one application's detail and the targets.

Workspace scoped. Reads need the viewer permission of the workspace (`read`); a target change needs workspace admin
(`config`) and is audited BEFORE it is applied. Plain `def` handlers (thread pool), bounded to MAX_DAYS. Rust computes every
figure (`enforcement_coverage`); this module moves rows. With the `enforcement_coverage` flag off every route answers 404
`coverage_disabled`. Content-free: counts, application ids and names, node labels (bounded), percentages.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable

from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import enforcement_coverage as ec
from context_compiler.catalog_api import _bad

logger = logging.getLogger("context_compiler.enforcement_coverage_api")
MAX_BODY = 4_000
GROUPS = ("application", "workspace")


def register_routes(app: Any, get_db: Callable[[], Any], audit_strict: Callable, scoped_workspace: Callable,
                    clock: Callable[[], int] = lambda: int(time.time() * 1000)) -> None:
    """`clock()` -> now in unix milliseconds (tests pass a fixed one)."""

    def _gate(request: Request, write: bool = False):
        if not ec.flag_on():
            return None, None, JSONResponse({"error": "coverage_disabled"}, status_code=404)
        ws, refused = scoped_workspace(request, write=write)
        if refused is not None:
            return None, None, refused
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return None, None, _bad(503, "coverage needs the database")
        try:  # the Feature Map with the admin switches of this workspace's scope ladder (Rust decides; 404 when narrowed off)
            with _conn(db) as c:
                on = ec.enabled_for(c, ws)
                c.commit()
        except Exception:  # noqa: BLE001 - the install-level flag above already passed
            on = True
        if not on:
            return None, None, JSONResponse({"error": "coverage_disabled"}, status_code=404)
        return ws, db, None

    def _conn(db: Any):
        return (getattr(db, "_system_connection", None) or db._pool.connection)()

    def _read(request: Request, days: int, group_by: str, application: Any = None):
        ws, db, refused = _gate(request)
        if refused is not None:
            return refused
        if group_by not in GROUPS:
            return _bad(422, "group_by must be application or workspace")
        try:
            with _conn(db) as c:
                if not getattr(db, "read_only", False):
                    ec.refresh_and_alert(c, ws, clock())
                body = ec.report(c, ws, days, group_by, clock(), application)
                body["proxy_observed"] = ec.proxy_observed(c, ws, days, clock())
                c.commit()
        except Exception as e:  # noqa: BLE001
            logger.warning("coverage read failed: %s", type(e).__name__)
            return _bad(503, "coverage_unavailable")
        if application is not None and not body.get("application_known") and not body["groups"][0]["calls"]:
            return JSONResponse({"error": "application_not_found"}, status_code=404)
        return body

    @app.get("/api/governance/coverage")
    def get_coverage(request: Request, days: int = 30, group_by: str = "application"):
        return _read(request, days, group_by)

    @app.get("/api/governance/coverage/targets")
    def get_targets(request: Request):
        ws, db, refused = _gate(request)
        if refused is not None:
            return refused
        try:
            with _conn(db) as c:
                out = {"targets": ec.list_targets(c, ws), "defaults": ec.schema()["defaults"], "workspace": ws}
                c.commit()
        except Exception as e:  # noqa: BLE001
            logger.warning("coverage targets read failed: %s", type(e).__name__)
            return _bad(503, "coverage_unavailable")
        return out

    @app.put("/api/governance/coverage/targets")
    async def put_targets(request: Request):
        from starlette.concurrency import run_in_threadpool
        ws, db, refused = _gate(request, write=True)
        if refused is not None:
            return refused
        if getattr(db, "read_only", False):
            return _bad(503, "no writable database")
        try:
            raw = await request.body()
            body = json.loads(raw or b"{}") if len(raw) <= MAX_BODY else None
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            return _bad(400, "send a JSON object (at most 4 kB)")
        # validate first (Rust): a refused body is never audited as a change and never applied
        v = ec.op("validate_target", body)
        if not v["ok"]:
            return JSONResponse({"error": "invalid_target", "errors": v["errors"]}, status_code=422)
        user = getattr(request.state, "user", None) or {}
        actor = str(user.get("sub") or "unknown")
        try:  # audit BEFORE apply: the change is not made when the row cannot be written
            await audit_strict(actor, "coverage_target_change", f"{body['scope_kind']}:{body['scope_id']}", request,
                               detail=json.dumps({k: body.get(k) for k in ("scope_kind", "scope_id", "target_pct", "min_calls",
                                                                           "window_days", "margin_pct", "alerts_on")})[:1500])
        except Exception:  # noqa: BLE001
            return _bad(503, "the change could not be audit-logged, so it was not applied")

        def go():
            with _conn(db) as c:
                try:
                    out = ec.put_target(c, ws, body, actor)
                    c.commit()
                    return out
                except Exception:
                    c.rollback()
                    raise

        try:
            return await run_in_threadpool(go)
        except ValueError as e:
            try:
                errors = json.loads(str(e))
            except Exception:  # noqa: BLE001
                errors = [{"field": "body", "code": "invalid"}]
            return JSONResponse({"error": "invalid_target", "errors": errors}, status_code=422)
        except Exception as e:  # noqa: BLE001
            logger.warning("coverage target change failed: %s", type(e).__name__)
            return _bad(503, "coverage_unavailable")

    @app.get("/api/governance/coverage/{application}")
    def get_coverage_application(application: str, request: Request, days: int = 30):
        return _read(request, days, "application", application)
