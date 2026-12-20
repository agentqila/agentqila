"""Routes of the async evaluation pipeline (phase E8).

- GET  /api/settings/evaluation/coverage   the coverage settings, the metric table, the live estimate (`?preview=<json values>`
                                           computes the estimate and the refusals for unsaved values; nothing is written)
- PUT  /api/settings/evaluation/coverage   change them ({"values": {...}}; Rust validates; workspace admin + config; audited first)
- GET  /api/eval/pipeline/status           queue depth and age, time to score, counts by state and reason, spend, workers, pause reason
- POST /api/eval/pipeline/retry            re-queue the failed and dead-lettered jobs (workspace admin + config; audited first)
- GET  /api/eval/jobs?run_id=              the jobs and scores of one run (read)

Decisions are Rust's (`eval_coverage_*`); this module reads, formats and enforces who may do what.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import eval_coverage as ecov
from context_compiler import eval_judging as ejs
from context_compiler import eval_pipeline_workers as epw
from context_compiler.catalog_api import _bad

logger = logging.getLogger("context_compiler.eval_pipeline_api")
MAX_BODY = 8_000
MAX_PREVIEW = 4_000


def register_routes(app: Any, get_db: Callable[[], Any], audit_strict: Callable, scoped_workspace: Callable,
                    inputs: Callable[[str], tuple], workers: Callable[[], Any] = lambda: None) -> None:
    """`inputs(ws)` -> (privacy mode, content storage on or None, org ceiling), the Protection resolver's answer;
    `workers()` -> the running `PipelineWorkers` (or None)."""

    def _db_or_503():
        db = get_db()
        return (db, None) if db is not None and hasattr(db, "_pool") else (None, _bad(503, "evaluation needs the database"))

    def _can_edit(request: Request) -> bool:
        return scoped_workspace(request, write=True)[1] is None

    def _view(db, ws, request, preview=None, can=None):
        mode, store, ceiling = inputs(ws)
        with db._pool.connection() as c:
            v = ecov.view(c, ws, environ=os.environ, ceiling=ceiling, privacy_mode=mode, store_content=store,
                          can_edit=_can_edit(request) if can is None else can, preview=preview)
            c.rollback()
            return v

    @app.get("/api/settings/evaluation/coverage")
    def get_coverage(request: Request, preview: str = ""):
        ws, refused = scoped_workspace(request)
        if refused is not None:
            return refused
        db, err = _db_or_503()
        if err is not None:
            return err
        pv = None
        if preview:
            if len(preview) > MAX_PREVIEW:
                return _bad(400, "preview is at most 4 kB")
            try:
                pv = json.loads(preview)
                if not isinstance(pv, dict):
                    raise ValueError
            except ValueError:
                return _bad(400, 'preview must be a JSON object {"name": value}')
        try:
            return _view(db, ws, request, pv)
        except Exception as e:
            logger.warning("coverage view failed: %s", type(e).__name__)
            return _bad(503, "coverage settings could not be read")

    @app.put("/api/settings/evaluation/coverage")
    async def put_coverage(request: Request):
        db, err = _db_or_503()
        if err is not None or getattr(db, "read_only", False):
            return err or _bad(503, "no writable database: coverage cannot be changed")
        ws, refused = scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        try:
            body = await request.json()
        except Exception:
            return _bad(400, 'send {"values": {...}}')
        vals = body.get("values") if isinstance(body, dict) else None
        if not isinstance(vals, dict) or not vals or len(json.dumps(body, default=str)) > MAX_BODY:
            return _bad(400, 'send {"values": {name: value}} (at most 8 kB)')
        mode, store, ceiling = await run_in_threadpool(lambda: inputs(ws))
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")

        def apply(dry: bool):
            with db._pool.connection() as c:
                try:
                    r = ecov.save(c, ws, vals, actor, environ=os.environ, ceiling=ceiling, dry_run=dry)
                except Exception:
                    c.rollback()
                    raise
                if dry:
                    c.rollback()
                else:
                    c.commit()
                return r
        try:  # a dry run first: a refused change is answered before anything is audited or written
            await run_in_threadpool(lambda: apply(True))
        except ecov.CoverageError as e:
            return JSONResponse({"error": e.code, "errors": e.errors}, status_code=e.status)
        try:
            await audit_strict(actor, "evaluation_coverage_change", ws, request, detail=json.dumps(vals, sort_keys=True, default=str)[:2000])
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")
        try:
            await run_in_threadpool(lambda: apply(False))
        except ecov.CoverageError as e:
            return JSONResponse({"error": e.code, "errors": e.errors}, status_code=e.status)
        return await run_in_threadpool(lambda: _view(db, ws, request, None, True))

    @app.get("/api/eval/pipeline/status")
    def get_pipeline_status(request: Request):
        ws, refused = scoped_workspace(request)
        if refused is not None:
            return refused
        db, err = _db_or_503()
        if err is not None:
            return err
        try:
            mode, store, ceiling = inputs(ws)
            with db._pool.connection() as c:
                row = ejs.load_row(c, ws)
                values = ecov.values_of(ecov.resolve(row["settings"], os.environ))
                jv = ejs.values_of(ejs.resolve(row["settings"], os.environ, ceiling))
                import json as _j
                from context_compiler import _core
                eff = _j.loads(_core.eval_judging_effective(_j.dumps(jv), _j.dumps(ejs.context(mode, store, ceiling, jv, os.environ))))
                w = workers()
                d = epw.status(c, ws, values=values, effective=eff, local=w.local_state() if w is not None else None)
                c.rollback()
                return d
        except Exception as e:
            logger.warning("pipeline status failed: %s", type(e).__name__)
            return _bad(503, "pipeline status could not be read")

    @app.post("/api/eval/pipeline/retry")
    async def post_pipeline_retry(request: Request):
        db, err = _db_or_503()
        if err is not None or getattr(db, "read_only", False):
            return err or _bad(503, "no writable database: jobs cannot be retried")
        ws, refused = scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        try:
            await audit_strict(actor, "evaluation_pipeline_retry", ws, request, detail="{}")
        except Exception:
            return _bad(503, "the retry could not be audit-logged, so it was not run")

        def go():
            with db._pool.connection() as c:
                n = epw.retry_failed(c, ws)
                c.commit()
                return {"requeued": n}
        return await run_in_threadpool(go)

    @app.get("/api/eval/jobs")
    def get_eval_jobs(request: Request, run_id: str = ""):
        ws, refused = scoped_workspace(request)
        if refused is not None:
            return refused
        run_id = run_id.strip()
        if not run_id or len(run_id) > 64:
            return _bad(422, "run_id is required")
        db, err = _db_or_503()
        if err is not None:
            return err
        try:
            with db._pool.connection() as c:
                values = ecov.values_of(ecov.resolve(ejs.load_row(c, ws)["settings"], os.environ))
                d = epw.jobs_for_run(c, ws, run_id, values)
                c.rollback()
                return d
        except Exception as e:
            logger.warning("jobs read failed: %s", type(e).__name__)
            return _bad(503, "jobs could not be read")
