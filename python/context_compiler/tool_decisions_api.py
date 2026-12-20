"""Tool decision endpoints (spec Phase B API) and the weekly Advisor fixes. Registered by dashboard/server.py with
one call (register_routes); errors are fixed messages (no driver text, which can carry the DSN)."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from context_compiler import tool_decisions_store as store
from context_compiler.advisor_tool_decisions import TOP_TOOL_FIXES, WEEK_DAYS, to_top_fix, weekly_findings
from context_compiler.telemetry_catalog import CLIENTS

logger = logging.getLogger("context_compiler.tool_decisions")

MAX_DAYS = 30
#: Shown with an empty summary: no rows is either nothing recorded yet or recording switched off on the proxy.
EMPTY_NOTE = ("No tool decisions recorded in this window. The proxy records them by default; "
              "CC_PROXY_TOOL_DECISIONS=0 switches recording off.")


def parse_since(text: str, now: Any = None):
    """(since, None) or (None, error). Empty -> now - 7 days; clamped to at most MAX_DAYS ago."""
    now = now or datetime.now(timezone.utc)
    if not text:
        return now - timedelta(days=WEEK_DAYS), None
    try:
        dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None, "invalid since"
    dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return max(dt, now - timedelta(days=MAX_DAYS)), None


def weekly_tool_report(db: Any, now: Any = None) -> dict:
    """The week's tool-decision findings in the Overview's group shape, with what they are based on:
    {"fixes", "decisions" (rows read; None when they could not be read), "partial" (the DECISION_ROWS cap was hit:
    only the newest rows were read), "limit"}. Never raises (never breaks the panel)."""
    out = {"fixes": [], "decisions": None, "partial": False, "limit": store.DECISION_ROWS}
    if not db:
        return out
    now = now or datetime.now(timezone.utc)
    try:
        with db._pool.connection() as conn:
            rows = store.fetch_decisions(conn, since=now - timedelta(days=WEEK_DAYS), limit=store.DECISION_ROWS)
        fixes = [to_top_fix(f) for f in weekly_findings(rows, now)[:TOP_TOOL_FIXES]]
        return {**out, "fixes": fixes, "decisions": len(rows), "partial": len(rows) >= store.DECISION_ROWS}
    except Exception as e:
        logger.warning("tool decision fixes not computed: %s", type(e).__name__)
        return out


def weekly_tool_fixes(db: Any, now: Any = None) -> list:
    """weekly_tool_report's fixes only; [] on any failure."""
    return weekly_tool_report(db, now)["fixes"]


def register_routes(app: Any, get_db: Callable[[], Any]) -> None:
    from context_compiler.dashboard.server import _bad, _is_uuid, _run_call

    def with_conn(db, fn):
        with db._pool.connection() as conn:
            return fn(conn)

    @app.get("/api/tool-decisions/summary")
    def tool_decisions_summary(since: str = "", client: str = "", run_id: str = ""):
        start, err = parse_since(since)
        if err:
            return _bad(400, err)
        if client and client not in CLIENTS:
            return _bad(400, "invalid client")
        if run_id and not _is_uuid(run_id):
            return _bad(400, "invalid run id")
        db = get_db()
        from context_compiler import view_level
        level = view_level.current_set()  # a department's or the org's run set (X-CC-Level), else today's read
        d, e = _run_call(db, lambda: with_conn(db, lambda c: store.summary(c, start, client or None,
                                                                           run_id.lower() or None,
                                                                           **({"run_set": level} if level else {}))))
        if e:
            return e
        d = {**d, **view_level.label(level)} if isinstance(d, dict) else d
        return {**d, "note": EMPTY_NOTE} if isinstance(d, dict) and not d.get("total") else d

    @app.get("/api/tool-decisions")
    def tool_decisions_rows(run_id: str = "", request_id: str = ""):
        if bool(run_id) == bool(request_id):
            return _bad(400, "give exactly one of run_id or request_id")
        if not _is_uuid(run_id or request_id):
            return _bad(400, "invalid id")
        db = get_db()
        d, e = _run_call(db, lambda: with_conn(db, lambda c: store.list_rows(
            c, run_id=run_id.lower() or None, request_id=request_id.lower() or None)))
        return e or d
