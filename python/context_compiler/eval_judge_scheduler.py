"""The background judging job of the dashboard process (never the proxy's request path).

Every `interval_s` (default 15 minutes) it looks at the workspaces whose stored switch is `content` (plus the local
install's `default` workspace when an environment variable sets the switch). For each it resolves the settings in Rust
(`eval_judging`), and runs `eval_traces.sample_and_judge` ONLY when the effective mode is `content`: every gate must
hold (not Sealed, content storage on for the scope, price known, key present, org ceiling). Anything less is a recorded
skip, never a call. `sample_and_judge` itself keeps the per-trace gates (unknown client skipped, a profile with content
storage off skipped, text scrubbed before it leaves) and the day cap; the last run is written back to the workspace's
row so the page can show it. A failure of one workspace never stops the others.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from context_compiler import eval_judging as ejs

logger = logging.getLogger("context_compiler.eval_judge_scheduler")
DEFAULT_INTERVAL_MIN = 15
FIRST_DELAY_S = 60.0
LOCAL_WORKSPACE = "ws_default"  # the settings key of a local install; the eval tables call it `default`


def interval_s(environ: Optional[dict] = None) -> float:
    env = os.environ if environ is None else environ
    try:
        return max(60.0, float(env.get("CC_EVAL_JUDGE_INTERVAL_MIN", DEFAULT_INTERVAL_MIN)) * 60.0)
    except ValueError:
        return DEFAULT_INTERVAL_MIN * 60.0


class JudgeScheduler:
    """`get_db()` -> the dashboard database; `context_for(ws)` -> (privacy_mode, store_content or None);
    `ceiling()` -> the org ceiling; `judge_factory` builds the judge (tests pass a fake)."""

    def __init__(self, get_db: Callable[[], Any], context_for: Callable[[str], tuple], ceiling: Callable[[], str], *,
                 environ: Optional[dict] = None, judge_factory: Optional[Callable] = None, client_limits: Optional[Callable[[], dict]] = None,
                 sampler: Optional[Callable] = None, shared: bool = False):
        self._db, self._ctx, self._ceiling = get_db, context_for, ceiling
        self.environ = os.environ if environ is None else environ
        self._factory = judge_factory or ejs.build_judge
        self._limits = client_limits
        self._sampler = sampler
        self.shared = shared
        self._task: Optional[asyncio.Task] = None
        self.ticks = 0

    # ---- one pass -----------------------------------------------------------------------------------------------
    def _connection(self, db):
        return getattr(db, "_system_connection", None) or db._pool.connection

    def workspaces(self, db) -> list:
        with self._connection(db)() as conn:
            try:
                found = ejs.workspaces_enabled(conn)
            except Exception:
                conn.rollback()
                found = []
        env_on = (self.environ.get("CC_EVAL_JUDGING") or "").strip() == "content"
        if env_on and not self.shared and LOCAL_WORKSPACE not in found:
            found.append(LOCAL_WORKSPACE)
        return found

    def run_workspace(self, db, ws: str, now: Optional[datetime] = None) -> dict:
        """One workspace: the recorded result (also written to its row)."""
        now = now or datetime.now(timezone.utc)
        state = {"at": now.isoformat(), "status": "skipped", "reason": "", "judged": 0, "selected": 0, "spend_usd": 0.0}
        connection = self._connection(db)
        with connection() as conn:
            row = ejs.load_row(conn, ws)
            ceiling = self._ceiling()
            values = ejs.values_of(ejs.resolve(row["settings"], self.environ, ceiling))
            mode, store = self._ctx(ws)
            ctx = ejs.context(mode, store, ceiling, values, self.environ)
            import json
            from context_compiler import _core
            eff = json.loads(_core.eval_judging_effective(json.dumps(values), json.dumps(ctx)))
            if eff["mode"] != "content":
                state.update(status="skipped", mode=eff["mode"],
                             reason=(eff["reasons"][0] if eff["reasons"] else f"judging is {eff['mode']}"))
                ejs.save_state(conn, ws, state)
                return state
            try:
                judge = self._factory(values, self.environ, privacy_mode=mode)
            except ValueError as e:
                state.update(status="error", reason=str(e), mode="content")
                ejs.save_state(conn, ws, state)
                return state
        from context_compiler import eval_runner as er, eval_traces as et
        sampler = self._sampler or et.sample_and_judge
        client_limits = (self._limits or et.client_limits_from_profiles)()
        metrics = [m for m in values["metrics"].split(",") if m]
        ev_ws = ejs.eval_workspace(ws)
        try:
            res = sampler(et.PgTraceReader(connection, ev_ws), er.PgStore(connection, workspace_id=ev_ws), judge=judge, workspace_id=ev_ws,
                          day=now.strftime("%Y-%m-%d"), metrics=metrics, rate=float(values["sample_rate"]) / 100.0, privacy_mode=mode,
                          workspace_settings={"eval.judge_content": "on"}, client_limits=client_limits,
                          day_budget_usd=float(values["daily_cap_usd"]), env=dict(self.environ))
            state.update(status=res.get("status") or "none", mode="content", candidates=res.get("candidates", 0),
                         selected=res.get("selected", 0), judged=res.get("judged", 0), skipped_no_content=res.get("skipped_no_content", 0),
                         spend_usd=float(res.get("spend_usd") or 0.0), reason="")
        except Exception as e:  # a judge refusal or a database error: recorded by type only, never with content
            logger.warning("judging run for %s failed: %s", ws, type(e).__name__)
            state.update(status="error", mode="content", reason=getattr(e, "code", None) or type(e).__name__)
        with connection() as conn:
            ejs.save_state(conn, ws, state)
        return state

    def tick(self) -> list:
        db = self._db()
        if db is None or getattr(db, "read_only", False) or not hasattr(db, "_pool"):
            return []
        out = []
        for ws in self.workspaces(db):
            try:
                out.append((ws, self.run_workspace(db, ws)))
            except Exception as e:
                logger.warning("judging tick for %s failed: %s", ws, type(e).__name__)
        self.ticks += 1
        return out

    # ---- the loop ------------------------------------------------------------------------------------------------
    async def _loop(self) -> None:
        await asyncio.sleep(FIRST_DELAY_S)
        while True:
            try:
                await asyncio.to_thread(self.tick)
            except Exception as e:
                logger.warning("judging tick failed: %s", type(e).__name__)
            await asyncio.sleep(interval_s(self.environ))

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
