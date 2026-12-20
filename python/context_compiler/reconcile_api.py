"""Invoice reconciliation routes (`/api/account/reconcile/*`). Registered by dashboard/server.py; every route is in
ROUTE_PERMISSIONS (`config`) and ROUTE_SCOPES (ACCOUNT: org admins), so only an administrator reaches them, in a local
install and in a shared one.

  GET  /api/account/reconcile/schema           providers (a dropdown), statuses, the thresholds in force
  GET  /api/account/reconcile/imports          the imports so far (metadata)
  POST /api/account/reconcile/imports          {provider, filename, text}: parse (Rust) and store an export
  GET  /api/account/reconcile/imports/{id}     the comparison with what was recorded, per day and model (Rust decides)

The file is never fetched from anywhere: it is the request body. Only days, model names, token counts and dollars are
stored. Every import is audited. Errors are fixed messages (no driver text, no file text).
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import catalog
from context_compiler import reconcile as rc
from context_compiler.catalog_api import _bad, _principal_dict

logger = logging.getLogger("context_compiler.reconcile_api")

IMPORT_ID = re.compile(r"^inv_[0-9a-f]{16}$")
#: The JSON body wraps the file text; leave room for escaping.
MAX_BODY = rc.MAX_FILE_BYTES + 1024 * 1024


def register_routes(app: Any, get_db: Callable[[], Any], audit_strict: Callable) -> None:
    def actor() -> str:
        return str(_principal_dict().get("sub") or "unknown")

    def db_or_error(write: bool = False):
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return None, _bad(503, "reconciliation needs the database")
        if write and getattr(db, "read_only", False):
            return None, _bad(403, "dashboard is read-only")
        return db, None

    @app.get("/api/account/reconcile/schema")
    def reconcile_schema():
        return rc.schema()

    @app.get("/api/account/reconcile/imports")
    async def reconcile_imports():
        db, err = db_or_error()
        if err is not None:
            return err

        def read() -> Any:
            with db._pool.connection() as conn:
                rows = rc.list_imports(conn, catalog.ORG_DEFAULT)
                conn.rollback()
                return rows
        try:
            return {"imports": await run_in_threadpool(read)}
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("reconcile list failed: %s", type(e).__name__)
            return _bad(503, "reconciliation request failed")

    @app.post("/api/account/reconcile/imports")
    async def reconcile_import(request: Request):
        db, err = db_or_error(write=True)
        if err is not None:
            return err
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY:
                return _bad(413, "file too large")
        try:
            body = json.loads(bytes(raw))
        except ValueError:
            return _bad(400, "invalid JSON body")
        if not isinstance(body, dict):
            return _bad(400, "body must be a JSON object")
        provider, text = body.get("provider"), body.get("text")
        filename = body.get("filename") if isinstance(body.get("filename"), str) else ""
        known = {p["id"] for p in rc.schema()["providers"]}
        if provider not in known:
            return _bad(422, "provider must be one of: " + ", ".join(sorted(known)))
        if not isinstance(text, str) or not text.strip():
            return _bad(422, "text (the file's content) is required")
        who = actor()

        def write() -> Any:
            with db._pool.connection() as conn:
                try:
                    out = rc.import_file(conn, catalog.ORG_DEFAULT, provider, filename, text.encode("utf-8"), who)
                    conn.commit()
                    return out
                except BaseException:
                    conn.rollback()
                    raise
        try:
            out = await run_in_threadpool(write)
        except rc.ReconcileError as e:
            return _bad(e.status, e.code if e.code != "invalid_file" else str(e))
        except Exception as e:  # noqa: BLE001
            logger.warning("reconcile import failed: %s", type(e).__name__)
            return _bad(503, "reconciliation request failed")
        try:  # the import stands; the audit row names it (metadata only)
            await audit_strict(who, "reconcile_import", out["import_id"], request, f"provider={provider} rows={out['rows']}")
        except Exception as e:  # noqa: BLE001
            logger.warning("reconcile audit failed: %s", type(e).__name__)
        return out

    @app.get("/api/account/reconcile/imports/{import_id}")
    async def reconcile_report(import_id: str, request: Request, workspace: str = "", department: str = ""):
        """The comparison with what was recorded, per day and model, plus `by_workspace`: the recorded side of the period
        split by workspace and department (narrowed by `workspace=a,b` / `department=c`). The invoice has no workspace, so
        the day and model comparison is always the whole organization's."""
        if not IMPORT_ID.match(import_id):
            return _bad(404, "import not found")
        db, err = db_or_error()
        if err is not None:
            return err
        from context_compiler import scoped_rows
        viewer = await run_in_threadpool(scoped_rows.viewer_scope, request, get_db, "reconciliation")
        flt = scoped_rows.filter_of(workspace, department)

        def read() -> Any:
            with db._pool.connection() as conn:
                out = rc.report(conn, catalog.ORG_DEFAULT, import_id)
                if out is not None:
                    try:
                        out["by_workspace"] = rc.workspace_split(conn, out["import"], viewer, flt)
                    except Exception as e:  # noqa: BLE001 - the comparison stands; the split says it is unavailable
                        logger.warning("reconcile workspace split failed: %s", type(e).__name__)
                        conn.rollback()
                        out["by_workspace"] = None
                conn.rollback()
                return out
        try:
            out = await run_in_threadpool(read)
        except rc.ReconcileError as e:
            return _bad(e.status, e.code)
        except Exception as e:  # noqa: BLE001
            logger.warning("reconcile report failed: %s", type(e).__name__)
            return _bad(503, "reconciliation request failed")
        return out if out is not None else _bad(404, "import not found")
