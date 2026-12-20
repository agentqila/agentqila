"""Bounded application-owned workflow expiry. No plaintext, decryption or keys needed."""
import asyncio
import contextvars
import logging
import os

from starlette.concurrency import run_in_threadpool
from context_compiler import workflow_store
from context_compiler.dashboard import scope

logger = logging.getLogger(__name__)


def sweep(db, limit=1000):
    """Only background context may use the owner's pool across workspaces."""
    if scope.current_scope() is not None:
        raise RuntimeError("workflow_maintenance_request_context_refused")
    if db is None or getattr(db, "read_only", False) or not hasattr(db, "_pool"):
        return {}
    with db._pool.connection() as conn:
        with conn.transaction():
            conn.execute("SET LOCAL statement_timeout='5s'")
            conn.execute("SET LOCAL lock_timeout='1s'")
            return workflow_store.purge_expired(conn, limit=limit)


def register(app, get_db):
    """Start from a clean context; never inherit an authenticated request's scope."""
    task = {"value": None}
    async def loop():
        try:
            interval = max(1, min(3600, int(os.environ.get("CC_WORKFLOW_EXPIRY_INTERVAL_S", "60"))))
        except ValueError:
            interval = 60
        while True:
            await asyncio.sleep(interval)
            try:
                await run_in_threadpool(sweep, get_db())
            except Exception as error:
                logger.warning("workflow expiry batch unavailable: %s", type(error).__name__)

    async def start():
        task["value"] = contextvars.Context().run(asyncio.create_task, loop())

    async def stop():
        if task["value"] is not None:
            task["value"].cancel()
            try:
                await task["value"]
            except asyncio.CancelledError:
                pass
    app.on_event("startup")(start)
    app.on_event("shutdown")(stop)
