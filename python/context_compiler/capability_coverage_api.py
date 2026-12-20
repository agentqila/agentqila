"""Route of capability coverage: `GET /api/w/{workspace_id}/governance/capability-coverage`.

Which of the nine angles each agent and registered tool of the workspace is covered on. Same gate as enforcement coverage
(the `enforcement_coverage` feature flag and its scope ladder: 404 `coverage_disabled`; 503 without a database; the
workspace scope refusal passes through). Reads need the viewer permission and the caller's membership of the path workspace.
The route moves rows: `capability_coverage` gathers the roster and the facts, Rust (`capability_matrix`) decides every state,
reason and percentage. Content-free: ids, counts, timestamps and reason codes only.

Caller contract (see `capability_coverage.facts_activity`): the roll-up is refreshed before the activity facts are read (only on
a writable database); filters narrow the roster before any fact is read; facts are gathered per kind so an agent and a tool
with the same id can never overwrite each other's evidence, and each subject is returned as its own object keyed by (kind, id).
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import capability_coverage as cc
from context_compiler import enforcement_coverage as ec
from context_compiler.catalog_api import _bad

logger = logging.getLogger("context_compiler.capability_coverage_api")
MAX_DAYS = ec.MAX_DAYS
_MODE_FILTERS = ("proxy", "embedded", "hybrid", "both", "observe_only")


def register_routes(app: Any, get_db: Callable[[], Any], scoped_workspace: Callable,
                    clock: Callable[[], int] = lambda: int(time.time() * 1000)) -> None:
    """`clock()` -> now in unix milliseconds (tests pass a fixed one)."""

    snap_lock = threading.Lock()
    snapped: dict = {}  # workspace -> the UTC day its snapshot was last taken (in this process)

    def _conn(db: Any):
        return (getattr(db, "_system_connection", None) or db._pool.connection)()

    def _gate(request: Request, workspace_id: str):
        if not ec.flag_on():
            return None, JSONResponse({"error": "coverage_disabled"}, status_code=404)
        ws, refused = scoped_workspace(request, write=False)
        if refused is not None:
            return None, refused
        if ws != workspace_id:  # the caller's workspace must be the one in the path
            return None, JSONResponse({"error": "workspace_not_in_scope", "reason": "that workspace is not the one you work in"},
                                      status_code=403)
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return None, _bad(503, "coverage needs the database")
        try:
            with _conn(db) as c:
                on = ec.enabled_for(c, ws)
                c.commit()
        except Exception:  # noqa: BLE001 - the install-level flag above already passed
            on = True
        if not on:
            return None, JSONResponse({"error": "coverage_disabled"}, status_code=404)
        return db, None

    def _trend(db: Any, ws: str, now: int) -> list:
        """The stored daily totals; the day's snapshot is taken at most once per workspace per UTC day (like the roll-up's
        throttle: the first request of the day writes it, a writable database only). Never raises: a failure is `[]`."""
        try:
            with _conn(db) as c:
                day = ec.today(now)
                if not getattr(db, "read_only", False):
                    with snap_lock:
                        due = snapped.get(ws) != day
                        if due:
                            snapped[ws] = day
                    if due:
                        try:
                            cc.snapshot(c, ws, now)
                            c.commit()
                        except Exception:  # noqa: BLE001 - retry on the next request
                            c.rollback()
                            with snap_lock:
                                snapped.pop(ws, None)
                            logger.warning("capability coverage snapshot failed")
                trend = cc.read_trend(c, ws, MAX_DAYS, now)
                c.commit()
                return trend
        except Exception as e:  # noqa: BLE001 - a trend problem never fails the matrix
            logger.warning("capability coverage trend failed: %s", type(e).__name__)
            return []

    @app.get("/api/w/{workspace_id}/governance/capability-coverage")
    def get_capability_coverage(workspace_id: str, request: Request, days: str = "30", application: str | None = None,
                                mode: str | None = None, department: str | None = None):
        db, refused = _gate(request, workspace_id)
        if refused is not None:
            return refused
        try:
            n = int(days)
        except ValueError:
            n = 0
        if not 1 <= n <= MAX_DAYS:
            return _bad(422, f"days must be between 1 and {MAX_DAYS}")
        if mode is not None and mode not in _MODE_FILTERS:
            return _bad(422, "mode must be proxy, embedded, hybrid, both or observe_only")
        want_mode = None if mode is None else cc._MODE_OF[mode]
        now = clock()
        d_from, d_to = cc.window(n, now)
        try:
            with _conn(db) as c:
                if not getattr(db, "read_only", False):
                    ec.refresh_and_alert(c, workspace_id, now)  # the data_guard facts read the roll-up
                # Tools are workspace-wide (no application, always proxy mode): the application and mode filters keep every tool.
                rows = [r for r in cc.roster(c, workspace_id)
                        if (r["kind"] == "tool" or ((application is None or r["application_id"] == application)
                                                    and (want_mode in (None, "observe_only") or r["mode"] == want_mode)))
                        and (department is None or r["department"] == department)]
                facts = cc.gather_facts(c, workspace_id, rows, d_from, d_to)
                c.commit()
            # an agent whose runs are all observed from outside (OTLP, Bedrock traces) is `observe_only` whatever its
            # application's integration mode; the mode filter is applied here, once the facts say which agents those are
            rows = [{**r, "mode": cc.effective_mode(r, facts.get((r["kind"], r["id"]), {}))} for r in rows]
            rows = [r for r in rows if r["kind"] == "tool" or want_mode is None or r["mode"] == want_mode]
            result = cc.matrix([{**r, "facts": facts.get((r["kind"], r["id"]), {})} for r in rows])
        except Exception as e:  # noqa: BLE001
            logger.warning("capability coverage read failed: %s", type(e).__name__)
            return _bad(503, "coverage_unavailable")
        cells: dict = {}
        for cell in result["cells"]:
            cells.setdefault((cell["kind"], cell["id"]), {})[cell["angle"]] = {"state": cell["state"], "reason": cell["reason"]}
        return {"days": n, "generated_at": now,
                "filters": {"application": application, "mode": want_mode, "department": department},
                "subjects": [{**r, "cells": cells.get((r["kind"], r["id"]), {})} for r in rows],
                "totals": result["totals"], "trend": _trend(db, workspace_id, now)}
