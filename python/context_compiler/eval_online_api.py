"""Routes of online quality (evaluation v2, phase E5): thresholds, per-agent trends and drift.

- GET  /api/settings/evaluation/quality   the thresholds of the caller's workspace (view: options, stored, effective per agent)
- PUT  /api/settings/evaluation/quality   replace them (Rust validates; workspace admin + config; audited first)
- GET  /api/eval/trends                   points {t, value, n, basis} of one metric (and agent), the threshold line and the decision
- GET  /api/eval/drift                    the existing production drift check (eval_drift.py) for the workspace, per agent

Decisions are Rust's (`quality_*`); this module only reads, formats and enforces who may do what.
"""
from __future__ import annotations

import json
import logging
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import eval_quality as eq
from context_compiler.catalog_api import _bad

logger = logging.getLogger("context_compiler.eval_online_api")

MAX_BODY = 20_000
READ_TIMEOUT_MS = 10_000


def evidence_links(metric: str, agent: str) -> dict:
    """Where a person goes to see the evidence of a metric: its trend, and the failing runs behind it."""
    q = urllib.parse.urlencode({k: v for k, v in (("metric", metric), ("agent", agent)) if v})
    return {"trend": f"/quality/results?{q}", "failing_runs": "/runs?" + urllib.parse.urlencode({"status": "failed", **({"agent": agent} if agent else {})})}


def register_routes(app: Any, get_db: Callable[[], Any], audit_strict: Callable, scoped_workspace: Callable,
                    cache: Optional[Callable] = None) -> None:
    """`scoped_workspace(request, write=False)` -> (workspace, refusal) is the dashboard's per-workspace settings guard.
    `cache(route, query, ttl, compute)` is the dashboard's read cache (single flight, 15 s): a Quality page asks for one trend per
    metric, each walking the run hierarchy, and a repeat visit within the window reads the earlier answer."""

    def _db_or_503():
        db = get_db()
        return (db, None) if db is not None and hasattr(db, "_pool") else (None, _bad(503, "evaluation needs the database"))

    def _ready(conn: Any) -> None:
        from context_compiler.migrations import ddl_enabled
        if ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
            conn.execute(eq.TABLE_SQL)  # a database that did not run the start-up schema (tests, a fresh local file)

    @app.get("/api/settings/evaluation/quality")
    def get_quality_thresholds(request: Request):
        ws, refused = scoped_workspace(request)
        if refused is not None:
            return refused
        db, err = _db_or_503()
        if err is not None:
            return err
        can_edit = scoped_workspace(request, write=True)[1] is None  # workspace admin + config
        try:
            with db._pool.connection() as c:
                if c.execute("SELECT to_regclass('cc_eval_quality_thresholds') IS NULL").fetchone()[0]:
                    return eq.view(_Empty(), ws, can_edit)
                v = eq.view(c, ws, can_edit)
                c.rollback()
                return v
        except eq.QualityError as e:
            return JSONResponse({"error": e.code, "errors": e.errors}, status_code=e.status)
        except Exception as e:
            logger.warning("quality thresholds read failed: %s", type(e).__name__)
            return _bad(503, "quality thresholds could not be read")

    @app.put("/api/settings/evaluation/quality")
    async def put_quality_thresholds(request: Request):
        db, err = _db_or_503()
        if err is not None or getattr(db, "read_only", False):
            return err or _bad(503, "no writable database: thresholds cannot be changed")
        ws, refused = scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        try:
            body = await request.json()
        except Exception:
            return _bad(400, 'send {"defaults": {...}, "agents": {...}, "window": "7d"}')
        if len(json.dumps(body, default=str)) > MAX_BODY:
            return _bad(400, "at most 20 kB")
        try:
            settings = eq.validate(body)  # Rust validates every threshold; nothing is audited or written when one is refused
        except eq.QualityError as e:
            return JSONResponse({"error": e.code, "errors": e.errors}, status_code=e.status)
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        try:
            await audit_strict(actor, "evaluation_quality_thresholds_change", ws, request, detail=json.dumps(settings, sort_keys=True)[:2000])
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")

        def go():
            with db._pool.connection() as c:
                _ready(c)
                eq.save(c, ws, settings, actor)
                c.commit()
                eq.clear_cache()
                return eq.view(c, ws, True)
        return await run_in_threadpool(go)

    @app.get("/api/eval/trends")
    def get_trends(metric: str = "", agent: str = "", window: str = "28d", bucket: str = "1d"):
        """Points of one metric: `{t (UTC bucket start), value (null for a gap), n, basis, partial, low_n}`, the threshold line
        and the latest decision. Buckets without observations are gaps, never interpolated."""
        metric, agent = metric.strip(), agent.strip()[:200]
        if metric not in eq.KNOWN:
            return _bad(422, "metric must be one of " + ", ".join(eq.KNOWN))
        if bucket not in eq.BUCKETS:
            return _bad(422, "bucket must be 1h or 1d")
        raw = window.strip().lower()
        hours = None
        if raw[:-1].isdigit() and raw[-1:] in "hd" and raw:
            hours = int(raw[:-1]) * (24 if raw[-1] == "d" else 1)
        if hours is None or not 1 <= hours <= 24 * 90:
            return _bad(422, "window must look like 24h, 7d or 28d (1 hour to 90 days)")
        unit, _ = eq.BUCKETS[bucket]
        if hours // (24 if unit == "day" else 1) > eq.MAX_BUCKETS:
            return _bad(422, f"that is more than {eq.MAX_BUCKETS} buckets; use a larger bucket or a shorter window")
        db, err = _db_or_503()
        if err is not None:
            return err
        from context_compiler.dashboard.scope import current_scope
        ws = str((current_scope() or {}).get("workspace") or "default")
        def compute():
            with db._pool.connection() as c:
                if c.execute("SELECT to_regclass('cc_eval_quality_thresholds') IS NULL").fetchone()[0]:
                    settings = {"defaults": {}, "agents": {}, "window": eq.DEFAULT_WINDOW}
                else:
                    settings = eq.load(c, ws)
                out = eq.trend(c, ws, metric, agent, hours, unit, settings=settings)
                out["alert"] = _alert_of(c, ws, out["decision"])
                c.rollback()
            return out
        try:
            out = (cache("/api/eval/trends", {"metric": metric, "agent": agent, "window": raw, "bucket": bucket}, 15, compute)
                   if cache is not None else compute())
        except eq.QualityError as e:
            return JSONResponse({"error": e.code, "errors": e.errors}, status_code=e.status)
        except Exception as e:
            logger.warning("trend read failed: %s", type(e).__name__)
            return _bad(503, "the trend could not be read")
        return {**out, "workspace": ws, "links": evidence_links(metric, agent)}

    @app.get("/api/eval/drift")
    def get_drift(agent: str = "", hours: int = 24, baseline_days: int = 7):
        """The existing production drift check (eval_drift.check) for this workspace: judged scores of the last `hours`
        against the trailing `baseline_days`, per agent and metric; Rust does the means, minimums and threshold."""
        from context_compiler import eval_drift
        from context_compiler.dashboard.scope import current_scope
        db, err = _db_or_503()
        if err is not None:
            return err
        ws = str((current_scope() or {}).get("workspace") or "default")
        hours, baseline_days = max(1, min(int(hours), 24 * 30)), max(1, min(int(baseline_days), 90))
        try:
            with db._pool.connection() as c:
                alerts = eval_drift.check(c, workspace_id=ws, window_hours=hours, baseline_days=baseline_days)
                c.rollback()
        except Exception as e:
            logger.warning("drift read failed: %s", type(e).__name__)
            return _bad(503, "drift could not be read")
        rows = [a for a in alerts if not agent or a["agent_id"] == agent]
        return {"workspace": ws, "window_hours": hours, "baseline_days": baseline_days, "min_samples": eval_drift.MIN_SAMPLES,
                "threshold_points": eval_drift.THRESHOLD_POINTS, "drifting": rows,
                "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}


def _alert_of(conn: Any, ws: str, decision: Any) -> Any:
    """The stored alert episode of a decision's subject (none, open, acknowledged or resolved), from the alert table."""
    if not decision:
        return None
    try:
        if conn.execute("SELECT to_regclass('cc_monitor_alerts') IS NULL").fetchone()[0]:
            return {"state": "none"}
        row = conn.execute("SELECT state, alert_key, severity FROM cc_monitor_alerts WHERE rule = 'quality_degraded' AND subject_kind = 'metric' "
                           "AND subject_id = %s AND workspace_id = %s ORDER BY last_seen DESC LIMIT 1", (decision["subject_id"], ws)).fetchone()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    return {"state": row[0], "key": row[1], "severity": row[2]} if row else {"state": "none"}


class _Empty:
    """A connection stand-in for a database without the thresholds table: every read is the empty default."""

    def execute(self, *_a, **_k):
        return self

    def fetchone(self):
        return (True,)  # "the table does not exist" for the to_regclass check in eq.load

    def fetchall(self):
        return []
