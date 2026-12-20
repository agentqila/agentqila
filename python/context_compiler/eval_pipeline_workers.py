"""The workers of the async evaluation pipeline and the status the page shows.

`PipelineWorkers` is ONE asyncio task in the dashboard process (never the proxy's request path). Every few seconds it
visits the workspaces that have coverage on (or jobs waiting), queues newly finished runs, applies backpressure and claims
jobs with `FOR UPDATE SKIP LOCKED`, judging up to `worker_concurrency` of them in parallel under the per-minute rate
limit. After three judge outages in a row it pauses (Rust `pause_s`) and records the reason for the page.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from context_compiler import _core
from context_compiler import eval_coverage as ecov
from context_compiler import eval_judging as ejs
from context_compiler import eval_pipeline as ep

logger = logging.getLogger("context_compiler.eval_pipeline_workers")
INTERVAL_S = 5.0
FIRST_DELAY_S = 20.0
TICK_BUDGET_S = 25.0
LOCAL_WORKSPACE = "ws_default"
CONTEXT_TTL_S = 5.0


def interval_s(environ: Optional[dict] = None) -> float:
    env = os.environ if environ is None else environ
    try:
        return max(1.0, float(env.get("CC_EVAL_PIPELINE_INTERVAL_S", INTERVAL_S)))
    except ValueError:
        return INTERVAL_S


class PipelineWorkers:
    """`get_db()` -> the dashboard database; `context_for(ws)` -> (privacy_mode, store_content or None); `ceiling()` -> the
    org ceiling; `judge_factory` builds the judge (tests pass a fake one that talks to a local fake server)."""

    def __init__(self, get_db: Callable[[], Any], context_for: Callable[[str], tuple], ceiling: Callable[[], str], *,
                 environ: Optional[dict] = None, judge_factory: Optional[Callable] = None, client_limits: Optional[Callable[[], dict]] = None,
                 shared: bool = False, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 sleep: Callable[[float], None] = time.sleep, store_factory: Optional[Callable] = None):
        self._db, self._ctx, self._ceiling = get_db, context_for, ceiling
        self.environ = os.environ if environ is None else environ
        self._factory = judge_factory or ejs.build_judge
        self._limits = client_limits
        self.shared, self.clock, self._sleep, self._store_factory = shared, clock, sleep, store_factory
        self._task: Optional[asyncio.Task] = None
        self._outages: dict = {}
        self._calls: dict = {}
        self._ctx_cache: dict = {}
        self.ticks = 0
        self.last_tick_at: Optional[str] = None
        self.last_error: Optional[str] = None

    # ---- helpers --------------------------------------------------------------------------------------------------
    def _connection(self, db):
        return getattr(db, "_system_connection", None) or db._pool.connection

    def workspaces(self, db) -> list:
        with self._connection(db)() as conn:
            try:
                found = list(ejs.workspaces_enabled(conn))
                found += [r[0] for r in conn.execute("SELECT workspace_id FROM cc_eval_judging_settings WHERE settings->>'coverage_mode' IS NOT NULL "
                                                     "AND settings->>'coverage_mode' <> 'off'").fetchall()]
                found += [r[0] for r in conn.execute("SELECT DISTINCT workspace_id FROM cc_eval_jobs WHERE state IN ('queued', 'claimed')").fetchall()]
                conn.commit()
            except Exception:
                conn.rollback()
                found = []
        if (self.environ.get("CC_EVAL_JUDGING") or "").strip() == "content" and not self.shared:
            found.append(LOCAL_WORKSPACE)
        return sorted(set(found))

    def _protection(self, ws: str) -> tuple:
        """(privacy mode, content storage) of a workspace, asked at most every CONTEXT_TTL_S (it may call the proxy)."""
        hit = self._ctx_cache.get(ws)
        if hit and time.monotonic() - hit[0] < CONTEXT_TTL_S:
            return hit[1]
        val = self._ctx(ws)
        self._ctx_cache[ws] = (time.monotonic(), val)
        return val

    def _context(self, conn: Any, ws: str) -> ep.JobContext:
        row = ejs.load_row(conn, ws)
        ceiling = self._ceiling()
        jvalues = ejs.values_of(ejs.resolve(row["settings"], self.environ, ceiling))
        values = ecov.values_of(ecov.resolve(row["settings"], self.environ))
        mode, store = self._protection(ws)
        ictx = ejs.context(mode, store, ceiling, jvalues, self.environ)
        eff = json.loads(_core.eval_judging_effective(json.dumps(jvalues), json.dumps(ictx)))
        from context_compiler import eval_traces as et
        limits = (self._limits or et.client_limits_from_profiles)()
        ctx = ep.JobContext(ws, values, jvalues, mode or "standard", eff, store, limits, dict(self.environ), self._factory)
        return ctx

    # ---- one workspace --------------------------------------------------------------------------------------------
    def tick_workspace(self, db, ws: str, now: Optional[datetime] = None) -> dict:
        now = now or self.clock()
        connection = self._connection(db)
        out = {"ws": ws, "queued": 0, "processed": 0, "paused": False, "skipped_backpressure": 0}
        with connection() as conn:
            ctx = self._context(conn, ws)
            if ctx.values["coverage_mode"] == "off":
                out["skipped_off"] = ep.skip_all_queued(conn, ws, "skipped_coverage_off", "Coverage was turned off before this job ran.", now)
                conn.commit()
                return out
            if ctx.effective["mode"] == "content":
                from context_compiler import judge_engine as _je  # D14: a workspace with an enabled judge rule is not scanned twice
                if _je.workspace_has_enabled_rule(conn, ws):
                    out["skipped_scan"] = "judge_rule"
                else:
                    out["queued"] = ep.scan(conn, ws, ctx.values, now)
            out["skipped_backpressure"] = ep.apply_backpressure(conn, ws, int(ctx.values["queue_max_age_s"]), now)
            st = ep._pipeline_state(conn, ws)
            conn.commit()
        paused_until = st.get("paused_until")
        if paused_until and datetime.fromisoformat(paused_until) > now:
            out["paused"] = True
            return out
        limit_per_min = int(ctx.values["rate_limit_per_min"])
        conc = int(ctx.values["worker_concurrency"])
        deadline = time.monotonic() + TICK_BUDGET_S
        window = self._calls.setdefault(ws, deque())
        while time.monotonic() < deadline:
            t = time.monotonic()
            while window and t - window[0][0] > 60.0:
                window.popleft()
            used = sum(n for _t, n in window)
            room = limit_per_min - used
            if room <= 0:
                out["rate_limited"] = True
                break
            with connection() as conn:
                jobs = ep.claim(conn, ws, self.clock(), min(conc, room), visibility_s=int(_core_visibility()), max_attempts=ctx.max_attempts)
                conn.commit()
            if not jobs:
                break
            with ThreadPoolExecutor(max_workers=max(1, conc)) as ex:
                results = list(ex.map(lambda j: ep.process(connection, ctx, j, self.clock(), store_factory=self._store_factory), jobs))
            for r in results:
                window.append((time.monotonic(), max(1, int(r.get("calls") or 0))))
                out["processed"] += 1
            if self._after(connection, ws, results):
                out["paused"] = True
                break
        return out

    def _after(self, connection, ws: str, results: list) -> bool:
        """Count outages in a row; pause (and say why) once Rust says so. True when paused."""
        n = self._outages.get(ws, 0)
        last_error = None
        for r in results:
            if r.get("outage"):
                n += 1
                last_error = r.get("error")
            elif r.get("state") == "done":
                n = 0
        changed = n != self._outages.get(ws, 0)
        self._outages[ws] = n
        if not changed and last_error is None:
            return False
        secs = int(_core.eval_coverage_pause_s(n))
        now = self.clock()
        with connection() as conn:
            if secs > 0:
                ep._save_pipeline_state(conn, ws, {"outages": n, "paused_until": (now + timedelta(seconds=secs)).isoformat(),
                                                   "pause_reason": f"Judge outage: {last_error or 'unreachable'} ({n} in a row). Workers resume after {secs} s; nothing is lost."})
            elif n == 0:
                ep._save_pipeline_state(conn, ws, {"outages": 0, "paused_until": None, "pause_reason": None})
            else:
                ep._save_pipeline_state(conn, ws, {"outages": n})
            conn.commit()
        return secs > 0

    # ---- the pass and the loop ----------------------------------------------------------------------------------------
    def tick(self) -> list:
        db = self._db()
        if db is None or getattr(db, "read_only", False) or not hasattr(db, "_pool"):
            return []
        out = []
        for ws in self.workspaces(db):
            try:
                out.append(self.tick_workspace(db, ws))
            except Exception as e:
                self.last_error = type(e).__name__
                logger.warning("evaluation pipeline tick for %s failed: %s", ws, type(e).__name__)
        self.ticks += 1
        self.last_tick_at = self.clock().isoformat()
        return out

    async def _loop(self) -> None:
        await asyncio.sleep(FIRST_DELAY_S)
        while True:
            try:
                await asyncio.to_thread(self.tick)
            except Exception as e:
                self.last_error = type(e).__name__
                logger.warning("evaluation pipeline tick failed: %s", type(e).__name__)
            await asyncio.sleep(interval_s(self.environ))

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def local_state(self) -> dict:
        return {"running": self._task is not None and not self._task.done(), "ticks": self.ticks, "last_tick_at": self.last_tick_at,
                "last_error": self.last_error}


def _core_visibility() -> int:
    return int(ecov.metric_table()["visibility_timeout_s"])


# ---- status, retry and the per-run view (read by the routes) -------------------------------------------------------

def status(conn: Any, ws: str, *, values: dict, effective: dict, now: Optional[datetime] = None, local: Optional[dict] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    d0, m0 = ep.day_start(now), ep.month_start(now)
    since = now - timedelta(hours=24)
    counts = {r[0]: int(r[1]) for r in conn.execute("SELECT state, COUNT(*) FROM cc_eval_jobs WHERE workspace_id = %s AND "
                                                    "(state IN ('queued', 'claimed') OR created_at >= %s) GROUP BY state", (ws, since)).fetchall()}
    reasons = [{"state": r[0], "reason": r[1], "n": int(r[2])} for r in conn.execute(
        "SELECT state, reason, COUNT(*) FROM cc_eval_jobs WHERE workspace_id = %s AND created_at >= %s AND state NOT IN ('queued', 'claimed', 'done') "
        "GROUP BY state, reason ORDER BY COUNT(*) DESC LIMIT 20", (ws, since)).fetchall()]
    oldest = conn.execute("SELECT EXTRACT(EPOCH FROM (%s - MIN(created_at))) FROM cc_eval_jobs WHERE workspace_id = %s AND state = 'queued'",
                          (now, ws)).fetchone()[0]
    tt = conn.execute("""SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY x), percentile_cont(0.95) WITHIN GROUP (ORDER BY x), COUNT(*) FROM (
                           SELECT EXTRACT(EPOCH FROM (j.finished_at - r.ended_at)) AS x FROM cc_eval_jobs j JOIN cc_runs r ON r.run_id::text = j.run_id
                           WHERE j.workspace_id = %s AND j.state = 'done' AND j.finished_at >= %s) t""", (ws, since)).fetchone()
    spend = conn.execute("SELECT COALESCE(SUM(charge_usd) FILTER (WHERE charged_at >= %s), 0), COALESCE(SUM(charge_usd), 0) FROM cc_eval_jobs "
                         "WHERE workspace_id = %s AND charge_usd > 0 AND charged_at >= %s", (d0, ws, m0)).fetchone()
    st = ep._pipeline_state(conn, ws)
    paused = bool(st.get("paused_until") and datetime.fromisoformat(st["paused_until"]) > now)
    not_running = None
    if values["coverage_mode"] == "off":
        not_running = "Coverage is off."
    elif effective["mode"] != "content":
        not_running = (effective["reasons"][0] if effective["reasons"] else f"Evaluation judging is '{effective['mode']}', so nothing is judged.")
    ceiling_d, ceiling_m = ep._pos(values.get("budget_daily_usd")), ep._pos(values.get("budget_monthly_usd"))
    skipped = {k: v for k, v in counts.items() if k.startswith("skipped_")}
    return {"workspace_id": ws, "coverage_mode": values["coverage_mode"], "judging_effective": effective["mode"], "not_running_because": not_running,
            "queue": {"depth": counts.get("queued", 0), "claimed": counts.get("claimed", 0),
                      "oldest_age_s": int(oldest) if oldest is not None else None, "max_age_s": int(values["queue_max_age_s"])},
            "time_to_score_s": {"p50": round(float(tt[0]), 1) if tt[0] is not None else None, "p95": round(float(tt[1]), 1) if tt[1] is not None else None,
                                "n": int(tt[2]), "target_p50_s": 60},
            "counts_24h": {"done": counts.get("done", 0), "failed": counts.get("failed", 0), "dead": counts.get("dead", 0), "skipped": sum(skipped.values()),
                           "skipped_by_state": skipped, "skipped_budget": counts.get("skipped_budget", 0)},
            "reasons_24h": reasons,
            "spend": {"today_usd": round(float(spend[0]), 6), "month_usd": round(float(spend[1]), 6), "daily_cap_usd": ceiling_d,
                      "monthly_cap_usd": ceiling_m, "day": d0.strftime("%Y-%m-%d"), "day_basis": "UTC"},
            "workers": {**(local or {"running": False}), "paused": paused, "concurrency": int(values["worker_concurrency"]),
                        "rate_limit_per_min": int(values["rate_limit_per_min"]), "outages_in_a_row": int(st.get("outages") or 0)},
            "pause_reason": st.get("pause_reason") if paused else None, "paused_until": st.get("paused_until") if paused else None,
            "last_scan_at": st.get("last_scan_at"), "retryable": counts.get("failed", 0) + counts.get("dead", 0)}


def retry_failed(conn: Any, ws: str, now: Optional[datetime] = None) -> int:
    """Re-queue the failed and dead-lettered jobs of the workspace (attempts reset) and clear a pause."""
    now = now or datetime.now(timezone.utc)
    n = conn.execute("UPDATE cc_eval_jobs SET state = 'queued', attempts = 0, next_attempt_at = %s, created_at = %s, finished_at = NULL, claimed_until = NULL, "
                     "reason = '' WHERE workspace_id = %s AND state IN ('failed', 'dead')", (now, now, ws)).rowcount
    ep._save_pipeline_state(conn, ws, {"outages": 0, "paused_until": None, "pause_reason": None})
    return int(n)


def jobs_for_run(conn: Any, ws: str, run_id: str, values: dict) -> dict:
    """The jobs of one run and its scores, for the run's quality tab."""
    jobs = [{"metric": r[0], "state": r[1], "reason": r[2], "attempts": r[3], "priority": r[4], "cost_usd": float(r[5]),
             "created_at": r[6].isoformat() if r[6] else None, "finished_at": r[7].isoformat() if r[7] else None}
            for r in conn.execute("SELECT metric, state, reason, attempts, priority, charge_usd, created_at, finished_at FROM cc_eval_jobs "
                                  "WHERE workspace_id = %s AND run_id = %s ORDER BY job_id", (ws, run_id)).fetchall()]
    scores = [{"metric": r[0], "score": r[1], "unscored_code": r[2], "reason": r[3]} for r in conn.execute(
        "SELECT metric, score, unscored_code, reason FROM cc_eval_scores WHERE workspace_id = %s AND trace_ref = %s AND run_id LIKE 'prod-%%' "
        "ORDER BY created_at", (ejs.eval_workspace(ws), run_id)).fetchall()]
    return {"run_id": run_id, "coverage_mode": values["coverage_mode"], "jobs": jobs, "scores": scores,
            "units": {m["id"]: m["unit"] for m in ecov.metric_table()["metrics"]},
            "selected": [m for m in values["coverage_metrics"].split(",") if m]}
