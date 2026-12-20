"""GET /api/attachments/summary: attachment counts over a window (and run). Registered by dashboard/server.py with
one call (register_routes); rows hold enums, counts and digests only, so the route needs only `read`. Errors are
fixed messages (no driver text, which can carry the DSN)."""
from __future__ import annotations

from typing import Any, Callable

from context_compiler import attachments_store as store
from context_compiler.tool_decisions_api import parse_since


def register_routes(app: Any, get_db: Callable[[], Any]) -> None:
    from context_compiler.dashboard.server import _bad, _is_uuid, _run_call

    @app.get("/api/attachments/summary")
    def attachments_summary(since: str = "", run_id: str = ""):
        start, err = parse_since(since)
        if err:
            return _bad(400, err)
        if run_id and not _is_uuid(run_id):
            return _bad(400, "invalid run id")
        db = get_db()
        from context_compiler import view_level
        level = view_level.current_set()  # a department's or the org's run set (X-CC-Level), else today's read

        def read():
            with db._pool.connection() as conn:
                return store.summary(conn, start, run_id.lower() or None, **({"run_set": level} if level else {}))

        d, e = _run_call(db, read)
        return e or ({**d, **view_level.label(level)} if isinstance(d, dict) else d)
