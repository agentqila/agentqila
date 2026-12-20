"""Client-reported tool events (docs/client-tool-events.md): a hook or wrapper says a tool ran.

The proxy only infers what happened to a tool call from the `tool_result` the client sends on its NEXT request
(`tool_decisions.py`). This is the second, independent channel for audit and gap checking: best effort, not signed.
The record schema and every bound live in Rust (`cc_telemetry::client_event`, reached through
`_core.telemetry_client_event_validate`); this module only stores validated rows and reads them back.

Routes (registered by `register_routes`, one call from dashboard/server.py):
- `POST /api/client-tool-events`: permission `push` (the push token, or a loopback request in local mode), one record
  or a batch of at most 50. Every record is validated in Rust; bad ones are reported by index and not stored.
- `GET /api/client-tool-events/gap`: permission `read`; `gap_check` over a window.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

try:  # module level: with `from __future__ import annotations` FastAPI resolves the route annotation here
    from starlette.requests import Request
except ImportError:  # the web stack is not installed: register_routes is never called
    Request = Any

logger = logging.getLogger(__name__)

#: Largest request body accepted (50 records are about 15 KB).
MAX_BODY = 65536
#: A client-supplied timestamp further than this from the receive time is replaced by the receive time.
MAX_SKEW_S = 86400
MAX_DAYS = 30
DEFAULT_DAYS = 1
#: Events newer than this are not yet judged "client only": the proxy sees a result on the client's next request.
GRACE_S = 600
LIST_LIMIT = 200
#: A proxy decision may predate the matching client event by a little (clock skew, resent request).
PROXY_LOOKBACK = timedelta(hours=1)

INSERT_SQL = """INSERT INTO cc_client_tool_events (event_at, workspace_id, client, client_version, session_digest,
 tool_use_id, tool, command_class, phase, duration_ms)
VALUES (to_timestamp(%(event_at)s), %(workspace_id)s, %(client)s, %(client_version)s, %(session_digest)s,
 %(tool_use_id)s, %(tool)s, %(command_class)s, %(phase)s, %(duration_ms)s)"""

_CLIENT_SIDE = """FROM (SELECT DISTINCT tool_use_id FROM cc_client_tool_events
      WHERE event_at >= %(since)s AND event_at < %(until)s AND tool_use_id <> '') e
 WHERE {pred} EXISTS (SELECT 1 FROM cc_tool_decisions d WHERE d.tool_use_id = e.tool_use_id AND d.created_at >= %(since)s)"""
_PROXY_SIDE = """FROM (SELECT DISTINCT tool_use_id FROM cc_tool_decisions
      WHERE created_at >= %(since)s AND created_at < %(until)s AND tool_use_id <> '') d
 WHERE NOT EXISTS (SELECT 1 FROM cc_client_tool_events e WHERE e.tool_use_id = d.tool_use_id
                   AND e.event_at >= %(since)s - %(lookback)s::interval)"""
BOTH_SQL = "SELECT e.tool_use_id " + _CLIENT_SIDE.format(pred="")
ONLY_CLIENT_SQL = "SELECT e.tool_use_id " + _CLIENT_SIDE.format(pred="NOT")
ONLY_PROXY_SQL = "SELECT d.tool_use_id " + _PROXY_SIDE
NO_ID_SQL = """SELECT COUNT(*) FROM cc_client_tool_events
 WHERE event_at >= %(since)s AND event_at < %(until)s AND tool_use_id = ''"""


def validate(body: Any) -> dict:
    """`{"records": [...], "errors": [{"index", "error"}]}` from the Rust schema; ValueError for a bad body."""
    from context_compiler import _core
    return json.loads(_core.telemetry_client_event_validate(json.dumps(body)))


def insert_params(rec: dict, now: float | None = None, workspace_id: str = "ws_default") -> dict:
    """Parameters of one validated record. The client's timestamp is kept only when within a day of the receive time."""
    now = time.time() if now is None else now
    ts = rec.get("ts_ms")
    at = ts / 1000.0 if isinstance(ts, int) and abs(ts / 1000.0 - now) <= MAX_SKEW_S else now
    return {"event_at": at, "workspace_id": workspace_id, "client": rec["client"],
            "client_version": rec["client_version"], "session_digest": rec["session_id"],
            "tool_use_id": rec["tool_use_id"], "tool": rec["tool"], "command_class": rec["command_class"],
            "phase": rec["phase"], "duration_ms": rec.get("duration_ms")}


def store_records(conn: Any, records: list, now: float | None = None) -> int:
    """Insert validated records in one transaction; returns how many."""
    if not records:
        return 0
    with conn.cursor() as cur:
        cur.executemany(INSERT_SQL, [insert_params(r, now) for r in records])
    conn.commit()
    return len(records)


def _ids(conn: Any, sql: str, p: dict) -> tuple:
    """(ids up to LIST_LIMIT, count) of one gap query; the count is exact."""
    n = conn.execute(f"SELECT COUNT(*) FROM ({sql}) q", p).fetchone()[0]
    rows = conn.execute(sql + " ORDER BY 1 LIMIT %(limit)s", {**p, "limit": LIST_LIMIT}).fetchall()
    return [r[0] for r in rows], int(n)


def gap_check(conn: Any, since: datetime, now: datetime | None = None, grace_s: int = GRACE_S) -> dict:
    """Join client reports and proxy decisions on tool_use_id over [since, now - grace]. Ids only, lists capped at
    LIST_LIMIT (counts are exact). A tool_use_id is the join key because the client's session id is not the
    proxy's conversation key; events with no tool_use_id cannot be joined and are counted apart."""
    now = now or datetime.now(timezone.utc)
    until = now - timedelta(seconds=grace_s)
    p = {"since": since, "until": until, "lookback": PROXY_LOOKBACK}
    out: dict = {"since": since.isoformat(), "until": until.isoformat(), "grace_seconds": grace_s,
                 "list_limit": LIST_LIMIT}
    for key, sql in (("both", BOTH_SQL), ("client_only", ONLY_CLIENT_SQL), ("proxy_only", ONLY_PROXY_SQL)):
        ids, n = _ids(conn, sql, p)
        out[key] = {"count": n, "ids": ids, "truncated": n > len(ids)}
    out["client_events_without_id"] = int(conn.execute(NO_ID_SQL, p).fetchone()[0])
    return out


def parse_since(text: str, now: datetime | None = None):
    """(since, None) or (None, error): empty is one day back, never more than MAX_DAYS."""
    now = now or datetime.now(timezone.utc)
    if not text:
        return now - timedelta(days=DEFAULT_DAYS), None
    try:
        dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None, "invalid since"
    dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return max(dt, now - timedelta(days=MAX_DAYS)), None


def register_routes(app: Any, get_db: Callable[[], Any]) -> None:
    from starlette.concurrency import run_in_threadpool

    from context_compiler.dashboard.server import _bad, _run_call

    @app.post("/api/client-tool-events")
    async def post_client_tool_events(request: Request):
        db = get_db()
        if db is not None and getattr(db, "read_only", False):
            return _bad(403, "dashboard is read-only")
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return _bad(413, "body too large")
        try:
            body = json.loads(raw)
            checked = validate(body)
        except ValueError:  # not JSON, wrong shape, empty or over-sized batch: fixed message, never the value
            return _bad(400, "expected one record or a batch of at most 50 records")

        def write():
            with db._pool.connection() as conn:
                return store_records(conn, checked["records"])

        n, err = await run_in_threadpool(_run_call, db, write)
        if err:
            return err
        return {"ok": True, "stored": n, "rejected": len(checked["errors"]), "errors": checked["errors"]}

    @app.get("/api/client-tool-events/gap")
    def client_tool_events_gap(since: str = ""):
        start, err = parse_since(since)
        if err:
            return _bad(400, err)
        db = get_db()

        def read():
            with db._pool.connection() as conn:
                return gap_check(conn, start)

        d, e = _run_call(db, read)
        return e or d
