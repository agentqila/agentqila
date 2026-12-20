"""Pilot value report (ten-minute setup, Slice 10): `aq report pilot` and `GET /api/reports/pilot`.

Rust decides every number and renders every format (`_core.catalog_report`, crates/cc-catalog/src/report.rs). This module only
reads GROUPED COUNTS from tables that already exist and hands them over; it adds no table. Sources:

- `cc_runs` (runs that started in the window): `compression_tokens_saved`, `compression_usd_saved` (dollars the proxy priced with
  the install's price table when it recorded the run);
- `cc_tool_decisions` (proxy clients) and `cc_application_use_minutes` (applications, with the `would_deny` verdict that
  observe mode records): tool name, verdict word, count;
- `cc_telemetry`: requests with a secret / personal-data finding (a count; the detectors never keep the matched text).

A table this install lacks becomes `missing`, which Rust reports as `unavailable` with a reason, never as zero. No prompt,
response, rule text or secret is read. A shared-mode caller sees only its workspace's run set (the same SQL as the Guard series
reads); the application use minutes are limited to its workspaces. The connection is the caller's (row-level security applies).
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from context_compiler import _core

logger = logging.getLogger("context_compiler.pilot_report")

DEFAULT_SINCE = "7d"
ROW_CAP = 5000
STATEMENT_TIMEOUT_MS = 10_000

_RUNS = ("SELECT COALESCE(r.compression_tokens_saved, 0), COALESCE(r.compression_usd_saved, 0) FROM cc_runs r "
         "WHERE r.started_at >= %(since)s AND r.started_at < %(until)s{vis} LIMIT %(cap)s")
_TOOLS = ("SELECT d.tool, d.outcome, COUNT(*) FROM cc_tool_decisions d WHERE d.created_at >= %(since)s AND d.created_at < %(until)s"
          "{run_vis} GROUP BY 1, 2 LIMIT %(cap)s")
_USE = ("SELECT u.tool, u.verdict, SUM(u.count) FROM cc_application_use_minutes u WHERE u.minute >= %(since)s AND u.minute < %(until)s"
        "{ws_vis} GROUP BY 1, 2 LIMIT %(cap)s")
_FINDINGS = ("SELECT COUNT(*) FILTER (WHERE t.secrets_count > 0), COUNT(*) FILTER (WHERE t.pii_count > 0) FROM cc_telemetry t "
             "WHERE t.timestamp >= %(since)s AND t.timestamp < %(until)s AND (t.secrets_count > 0 OR t.pii_count > 0){run_vis}")


def call(request: dict) -> dict:
    """One call into the Rust core (op `pilot` or `render`); the answer's `ok` is checked by the caller."""
    return json.loads(_core.catalog_report(json.dumps(request, default=str)))


def _scoped(runs_filter: Optional[dict]) -> tuple:
    """(vis on cc_runs r, vis on a run-id column, workspace vis, params) of the caller's run set; all empty in local mode."""
    if runs_filter is None or ("workspace" not in runs_filter and "namespaces" not in runs_filter):
        return "", "", "", {}
    from context_compiler.catalog_store import RUN_SET_SQL, run_set_params
    vis = " AND COALESCE(r.parent_run_id, r.run_id) IN (" + RUN_SET_SQL + ")"
    run_vis = (" AND {col} IN (SELECT vx.run_id FROM cc_runs vx WHERE COALESCE(vx.parent_run_id, vx.run_id) IN ("
               + RUN_SET_SQL + "))")
    return vis, run_vis, " AND u.workspace_id = ANY(%(scope_workspaces)s::text[])", run_set_params(runs_filter)


def read_rows(conn: Any, since: datetime, until: datetime, runs_filter: Optional[dict] = None) -> dict:
    """The request fields of the Rust `pilot` op: `runs`, `tools`, `secrets`, `pii`, `missing`. Grouped counts only."""
    import psycopg
    vis, run_vis, ws_vis, scope = _scoped(runs_filter)
    params = {"since": since, "until": until, "cap": ROW_CAP, **scope}
    missing: list = []

    def fetch(source: str, sql: str) -> Optional[list]:
        try:
            conn.execute(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
            return conn.execute(sql, params).fetchall()
        except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):  # an install from before the table
            conn.rollback()
            missing.append(source)
            return None

    runs = fetch("runs", _RUNS.format(vis=vis)) or []
    tools = fetch("tools", _TOOLS.format(run_vis=run_vis.replace("{col}", "d.run_id") if run_vis else "")) or []
    use = fetch("use_minutes", _USE.format(ws_vis=ws_vis)) or []
    f = fetch("findings", _FINDINGS.format(run_vis=run_vis.replace("{col}", "t.run_id") if run_vis else ""))
    secrets, pii = (int(f[0][0] or 0), int(f[0][1] or 0)) if f else (0, 0)
    conn.rollback()
    return {"runs": [{"tokens_saved": int(t or 0), "usd_saved": float(u or 0)} for t, u in runs],
            "tools": [{"tool": str(t or ""), "verdict": str(v or ""), "n": int(n or 0)} for t, v, n in [*tools, *use]],
            "secrets": secrets, "pii": pii, "missing": missing}


def build(conn: Any, since: str = DEFAULT_SINCE, runs_filter: Optional[dict] = None, now_ms: Optional[int] = None) -> dict:
    """The pilot report for the last `since` (`<n>h` / `<n>d`). Raises ValueError with Rust's words on a bad window."""
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    window = call({"op": "pilot", "since": since, "now_ms": now_ms})
    if not window.get("ok"):  # only to validate the window and get its bounds from the one place that parses it
        raise ValueError(window.get("detail") or window.get("error") or "invalid request")
    p = window["report"]["period"]
    since_dt = datetime.fromtimestamp(p["since_ms"] / 1000.0, timezone.utc)
    until_dt = datetime.fromtimestamp(p["until_ms"] / 1000.0, timezone.utc) + timedelta(seconds=1)
    out = call({"op": "pilot", "since": since, "now_ms": now_ms, **read_rows(conn, since_dt, until_dt, runs_filter)})
    if not out.get("ok"):
        raise ValueError(out.get("detail") or out.get("error") or "invalid request")
    return out["report"]


def render(report: dict, fmt: str) -> str:
    out = call({"op": "render", "format": fmt, "report": report})
    if not out.get("ok"):
        raise ValueError(out.get("detail") or out.get("error") or "invalid request")
    return out["body"]


def register_routes(app: Any, get_db: Callable[[], Any], runs_filter: Callable[[], Optional[dict]]) -> None:
    """`GET /api/reports/pilot?since=7d` (read; workspace scope: the caller's run set). Plain `def` (thread pool)."""
    from starlette.responses import JSONResponse

    @app.get("/api/reports/pilot")
    def get_pilot_report(since: str = DEFAULT_SINCE):
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return JSONResponse({"error": "report_unavailable"}, status_code=503)
        try:
            with db._pool.connection() as conn:
                return build(conn, since, runs_filter())
        except ValueError as e:
            return JSONResponse({"error": "invalid_since", "detail": str(e)}, status_code=422)
        except Exception as e:  # noqa: BLE001
            logger.warning("pilot report failed: %s", type(e).__name__)
            return JSONResponse({"error": "report_unavailable"}, status_code=503)


FORMATS = ("md", "html", "json")


def report_cli(command: str, since: str = DEFAULT_SINCE, fmt: str = "md", dsn: Optional[str] = None, out=None) -> int:
    """`aq report pilot --since 7d --format md|html|json`: prints the report (exit 0), 2 on a bad window or no database."""
    import os
    import sys
    out = out or sys.stdout
    dsn = (dsn or os.environ.get("CC_METRICS_DSN") or "").strip()
    if command != "pilot":
        print(f"report: unknown report {command!r}", file=sys.stderr)
        return 2
    if not dsn:
        print("report: no database. Pass --dsn or set CC_METRICS_DSN (the install's own database).", file=sys.stderr)
        return 2
    try:
        import psycopg
        with psycopg.connect(dsn) as conn:
            rep = build(conn, since)
        out.write(render(rep, fmt).rstrip("\n") + "\n")
        return 0
    except ValueError as e:
        print(f"report: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 - never echo a DSN or a driver message
        print(f"report: the database could not be read ({type(e).__name__})", file=sys.stderr)
        return 2
