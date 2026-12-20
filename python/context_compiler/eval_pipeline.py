"""Async evaluation pipeline (phase E8): finished runs become jobs, workers judge them, the page shows the queue.

Rust decides (`_core.eval_coverage_*`): what to queue (`plan`), the privacy and size gates (`gate`), the spend
reservation (`reserve`), the retry rule (`retry`), backpressure and the pause after a judge outage. This module carries
the facts in and the answers out: it reads finished runs and their stored evidence, keeps the `cc_eval_jobs` rows, calls
the capped judge through the existing runner (`eval_runner`, scrub-before-send included) and writes `cc_eval_scores`.

Never the proxy request path: a finished run is found by a cheap poll over `cc_runs` (ended some seconds ago), and the
workers run in the dashboard process (see `PipelineWorkers`). Job rows hold ids, counts, codes and money only.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from context_compiler import _core
from context_compiler import eval_coverage as ecov
from context_compiler import eval_judging as ejs

logger = logging.getLogger("context_compiler.eval_pipeline")

QUIET_S = 20            # a run that has not moved for this long is finished
FIRST_SCAN_BACK_S = 600  # the first scan looks this far back, never at older history
SCAN_LIMIT = 500
MAX_ATTEMPTS = 5
MAX_TEXT = 20_000
MAX_CHUNKS = 30
MAX_TURNS = 40
JUDGE_MAX_TOKENS = 512
READABLE = ("redacted", "tokenized", "", None)
UNITS = {"faithfulness": ["faithfulness"], "answer_relevancy": ["answer_relevancy"], "completeness": ["task_completion"],
         "context_relevance": ["context_relevance"], "hallucination_judged": ["hallucination_judged"], "plan_adherence": ["plan_adherence"]}
TRANSIENT_CODES = ("judge_network", "judge_time_budget", "judge_bad_json", "judge_http_429")
_IN_WS = "COALESCE((SELECT w.workspace_id FROM cc_run_workspaces w WHERE w.run_id = {t}.run_id), 'ws_default') = %s"


def _utc(now: Optional[datetime] = None) -> datetime:
    return now or datetime.now(timezone.utc)


def day_start(now: datetime) -> datetime:
    return now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def month_start(now: datetime) -> datetime:
    return day_start(now).replace(day=1)


def _gate(facts: dict) -> dict:
    return json.loads(_core.eval_coverage_gate(json.dumps(facts)))


def _stricter(a: str, b: str) -> str:
    order = {"standard": 0, "encrypted": 1, "sealed": 2}
    a, b = a or "standard", b or "standard"
    return a if order.get(a, 3) >= order.get(b, 3) else b


# ---- enqueue ------------------------------------------------------------------------------------------------------

def _pipeline_state(conn: Any, ws: str) -> dict:
    return (ejs.load_row(conn, ws)["state"] or {}).get("pipeline", {})


def _save_pipeline_state(conn: Any, ws: str, patch: dict) -> None:
    conn.execute("""INSERT INTO cc_eval_judging_settings (workspace_id, state) VALUES (%s, jsonb_build_object('pipeline', %s::jsonb))
                    ON CONFLICT (workspace_id) DO UPDATE SET state = jsonb_set(COALESCE(cc_eval_judging_settings.state, '{}'::jsonb),
                    '{pipeline}', COALESCE(cc_eval_judging_settings.state->'pipeline', '{}'::jsonb) || %s::jsonb)""",
                 (ws, json.dumps(patch), json.dumps(patch)))


def scan(conn: Any, ws: str, values: dict, now: datetime, *, quiet_s: int = QUIET_S) -> int:
    """Queue the finished runs since the last scan that coverage selects. Returns the number of jobs inserted. The caller
    passes the resolved coverage `values` and has already checked that the judging mode is `content`."""
    st = _pipeline_state(conn, ws)
    upper = now - timedelta(seconds=quiet_s)
    since = datetime.fromisoformat(st["scan_ts"]) if st.get("scan_ts") else now - timedelta(seconds=FIRST_SCAN_BACK_S)
    rows = conn.execute("SELECT r.run_id::text, COALESCE(r.agent_name, ''), (r.errors > 0 OR r.blocked > 0), r.ended_at FROM cc_runs r "
                        "WHERE r.ended_at > %s AND r.ended_at <= %s AND " + _IN_WS.format(t="r") + " ORDER BY r.ended_at LIMIT %s",
                        (since, upper, ws, SCAN_LIMIT)).fetchall()
    today = {r[0]: int(r[1]) for r in conn.execute("SELECT agent, COUNT(DISTINCT run_id) FROM cc_eval_jobs WHERE workspace_id = %s "
                                                   "AND created_at >= %s GROUP BY agent", (ws, day_start(now))).fetchall()}
    inserted = 0
    for run_id, agent, failed, _ended in rows:
        plan = json.loads(_core.eval_coverage_plan(json.dumps(values), json.dumps(
            {"run_id": run_id, "agent": agent, "failed": bool(failed), "agent_enqueued_today": today.get(agent, 0)})))
        for p in plan:
            cur = conn.execute("INSERT INTO cc_eval_jobs (workspace_id, run_id, metric, priority, why, agent, created_at, next_attempt_at) "
                               "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (workspace_id, run_id, metric) DO NOTHING",
                               (ws, run_id, p["unit"], p["priority"], p["why"], agent[:200], now, now))
            if cur.rowcount:
                inserted += 1
                today[agent] = today.get(agent, 0) + 1
    new_ts = rows[-1][3] if len(rows) >= SCAN_LIMIT else upper
    _save_pipeline_state(conn, ws, {"scan_ts": new_ts.isoformat(), "last_scan_at": now.isoformat(), "last_scan_jobs": inserted})
    return inserted


# ---- queue management ---------------------------------------------------------------------------------------------

def finish(conn: Any, job_id: int, state: str, reason: str = "", *, charge: Optional[float] = None, now: Optional[datetime] = None) -> None:
    now = _utc(now)
    if charge is None:
        conn.execute("UPDATE cc_eval_jobs SET state = %s, reason = %s, finished_at = %s, claimed_until = NULL WHERE job_id = %s",
                     (state, reason[:300], now, job_id))
    else:
        conn.execute("UPDATE cc_eval_jobs SET state = %s, reason = %s, finished_at = %s, claimed_until = NULL, charge_usd = %s, "
                     "charged_at = CASE WHEN %s > 0 THEN COALESCE(charged_at, %s) ELSE NULL END WHERE job_id = %s",
                     (state, reason[:300], now, charge, charge, now, job_id))


def apply_backpressure(conn: Any, ws: str, max_age_s: int, now: datetime) -> int:
    """Skip the oldest low-priority queued jobs when the backlog is past the age limit. Each is recorded with its reason."""
    rows = conn.execute("SELECT job_id, priority, EXTRACT(EPOCH FROM (%s - created_at))::bigint FROM cc_eval_jobs "
                        "WHERE workspace_id = %s AND state = 'queued' ORDER BY created_at LIMIT 1000", (now, ws)).fetchall()
    jobs = [{"id": r[0], "priority": r[1], "age_s": max(0, int(r[2]))} for r in rows]
    ids = _core.eval_coverage_backpressure(json.dumps(jobs), int(max_age_s))
    if ids:
        conn.execute("UPDATE cc_eval_jobs SET state = 'skipped_backpressure', finished_at = %s, "
                     "reason = %s WHERE job_id = ANY(%s) AND state = 'queued'",
                     (now, f"Waited longer than {int(max_age_s)} s with a lower priority than newer work, so it was skipped to catch up."[:300], ids))
    return len(ids)


def skip_all_queued(conn: Any, ws: str, state: str, reason: str, now: datetime) -> int:
    cur = conn.execute("UPDATE cc_eval_jobs SET state = %s, reason = %s, finished_at = %s WHERE workspace_id = %s AND state = 'queued'",
                       (state, reason[:300], now, ws))
    return cur.rowcount


def claim(conn: Any, ws: str, now: datetime, limit: int, *, visibility_s: int, max_attempts: int = MAX_ATTEMPTS) -> list:
    """Claim up to `limit` jobs: queued and due, or claimed with an expired visibility timeout. `FOR UPDATE SKIP LOCKED`:
    two workers never take the same job. A job whose attempts are used up is dead-lettered instead."""
    conn.execute("UPDATE cc_eval_jobs SET state = 'dead', reason = 'claimed too often without finishing', finished_at = %s, claimed_until = NULL "
                 "WHERE workspace_id = %s AND state = 'claimed' AND claimed_until < %s AND attempts >= %s", (now, ws, now, max_attempts))
    rows = conn.execute(
        """WITH c AS (SELECT job_id FROM cc_eval_jobs WHERE workspace_id = %s
                        AND ((state = 'queued' AND next_attempt_at <= %s) OR (state = 'claimed' AND claimed_until < %s))
                      ORDER BY priority DESC, created_at DESC LIMIT %s FOR UPDATE SKIP LOCKED)
           UPDATE cc_eval_jobs j SET state = 'claimed', claimed_until = %s, attempts = j.attempts + 1
           FROM c WHERE j.job_id = c.job_id
           RETURNING j.job_id, j.run_id, j.metric, j.attempts, j.priority, j.agent, j.created_at, j.charge_usd""",
        (ws, now, now, limit, now + timedelta(seconds=visibility_s))).fetchall()
    return [{"job_id": r[0], "run_id": r[1], "metric": r[2], "attempts": r[3], "priority": r[4], "agent": r[5], "created_at": r[6],
             "charge_usd": float(r[7])} for r in rows]


def reserve(conn: Any, ws: str, job_id: int, request: float, ceilings: tuple, now: datetime) -> tuple:
    """Hold `request` USD for a job before its judge call. One advisory lock per workspace serialises the check and the
    write, and Rust adds what is settled and what is held by other jobs to the request: concurrent workers can never
    pass the ceiling together. Returns (ok, reason) with reason `daily` or `monthly` when refused."""
    daily, monthly = ceilings
    d0, m0 = day_start(now), month_start(now)
    with conn.transaction():  # the advisory lock lives until this block (or the caller's transaction) ends
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("eval-pipeline/" + ws,))
        row = conn.execute(
            """SELECT COALESCE(SUM(charge_usd) FILTER (WHERE state <> 'claimed' AND charged_at >= %s), 0),
                      COALESCE(SUM(charge_usd) FILTER (WHERE state = 'claimed' AND charged_at >= %s), 0),
                      COALESCE(SUM(charge_usd) FILTER (WHERE state <> 'claimed'), 0), COALESCE(SUM(charge_usd) FILTER (WHERE state = 'claimed'), 0)
               FROM cc_eval_jobs WHERE workspace_id = %s AND charge_usd > 0 AND charged_at >= %s AND job_id <> %s""",
            (d0, d0, ws, m0, job_id)).fetchone()
        ok, why = _core.eval_coverage_reserve(json.dumps({
            "spent_today": float(row[0]), "held_today": float(row[1]), "spent_month": float(row[2]), "held_month": float(row[3]),
            "daily": daily, "monthly": monthly, "request": request}))
        if ok:
            conn.execute("UPDATE cc_eval_jobs SET charge_usd = GREATEST(charge_usd, %s), charged_at = COALESCE(charged_at, %s) WHERE job_id = %s",
                         (request, now, job_id))
    return ok, why


# ---- evidence -------------------------------------------------------------------------------------------------------

def read_evidence(conn: Any, ws: str, run_id: str) -> dict:
    """The stored text of one run: the last answer, the question before it, retrieved chunks, the conversation, the plan
    (opt-in capture) and tool names. Each text is cut at MAX_TEXT characters, context at MAX_CHUNKS chunks, the
    conversation at its last MAX_TURNS turns (the documented size rule). Nothing is returned for another workspace."""
    rows = conn.execute(
        """SELECT t.id, t.source_name, t.source_type, c.original_text, c.protection FROM cc_telemetry t
           JOIN cc_content c ON c.packet_id = t.packet_id
           WHERE t.run_id = %s::uuid AND """ + _IN_WS.format(t="t") + """
             AND (t.source_name IN ('assistant_response', 'user_message') OR t.source_type = 'rag')
           ORDER BY t.id LIMIT 400""", (run_id, ws)).fetchall()
    answer = None
    for i, r in enumerate(rows):
        if r[1] == "assistant_response":
            answer = i
    ev: dict = {"input": "", "response": "", "context": [], "conversation": [], "plan": "", "protection": None, "tool_calls": None}
    if answer is not None:
        ev["response"] = (rows[answer][3] or "")[:MAX_TEXT]
        ev["protection"] = rows[answer][4]
        before = rows[:answer]
        for r in reversed(before):
            if r[1] == "user_message":
                ev["input"] = (r[3] or "")[:MAX_TEXT]
                break
        ev["context"] = [(r[3] or "")[:MAX_TEXT] for r in before if r[2] == "rag"][-MAX_CHUNKS:]
    ev["conversation"] = [{"role": "user" if r[1] == "user_message" else "assistant", "content": (r[3] or "")[:MAX_TEXT]}
                          for r in rows if r[1] in ("user_message", "assistant_response")][-MAX_TURNS:]
    # Opt-in plan text (plan_text_capture): its packet id is the plan tool span, so it is found through the run's spans.
    plan = conn.execute("SELECT c.original_text, c.protection FROM cc_content c JOIN cc_spans s ON s.span_id = c.packet_id "
                        "WHERE s.run_id = %s::uuid AND c.source_type = 'plan_text' ORDER BY c.created_at DESC LIMIT 1", (run_id,)).fetchone()
    ev["plan"] = (plan[0] or "")[:MAX_TEXT] if plan and plan[1] in READABLE else ""
    calls = conn.execute("SELECT tool FROM cc_tool_decisions WHERE run_id = %s::uuid ORDER BY id LIMIT 200", (run_id,)).fetchall()
    ev["tool_calls"] = [{"name": c[0], "args": {}} for c in calls] if calls else None
    return ev


def evidence_flags(ev: dict) -> dict:
    return {"input": bool(ev["input"]), "response": bool(ev["response"]), "retrieval_context": bool(ev["context"]),
            "plan": bool(ev["plan"]), "tool_calls": bool(ev["tool_calls"])}


def evidence_chars(ev: dict, unit: str) -> int:
    n = len(ev["input"]) + len(ev["response"]) + sum(len(c) for c in ev["context"])
    if unit == "completeness" and len(ev["conversation"]) >= 2:
        n = max(n, sum(len(t["content"]) for t in ev["conversation"]))
    if unit == "plan_adherence":
        n = len(ev["plan"]) + 40 * len(ev["tool_calls"] or [])
    return n


def run_row(conn: Any, ws: str, run_id: str):
    return conn.execute("SELECT r.client, r.privacy_mode, COALESCE(r.agent_name, ''), (r.errors > 0 OR r.blocked > 0) FROM cc_runs r "
                        "WHERE r.run_id = %s::uuid AND " + _IN_WS.format(t="r"), (run_id, ws)).fetchone()


# ---- one job ----------------------------------------------------------------------------------------------------------

class Outcome(dict):
    """`state`, `reason`, `charge`, `calls`, `error` of one processed job (content-free)."""


class JobContext:
    """What a worker needs for one workspace in one tick: resolved settings, the judge and the gate inputs."""

    def __init__(self, ws: str, values: dict, jvalues: dict, mode: str, effective: dict, store_content: Optional[bool], limits: dict,
                 environ: dict, judge_factory: Callable):
        self.ws, self.values, self.jvalues, self.privacy_mode = ws, values, jvalues, mode
        self.effective, self.store_content, self.limits = effective, store_content, limits
        self.environ, self.judge_factory = environ, judge_factory
        self.price = ecov.judge_price(jvalues)
        self.ceilings = (_pos(values.get("budget_daily_usd")), _pos(values.get("budget_monthly_usd")))
        self.max_attempts = MAX_ATTEMPTS


def _pos(v: Any) -> Optional[float]:
    try:
        f = float(v)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def _gate_facts(ctx: JobContext, unit: str, *, client: str, run_privacy: str, ev: Optional[dict], tokens: int) -> dict:
    limit = ctx.limits.get(client or "", {}).get("store_content")
    return {"coverage_mode": ctx.values["coverage_mode"], "effective_mode": ctx.effective["mode"],
            "effective_reason": (ctx.effective["reasons"] or [""])[0], "privacy_mode": _stricter(ctx.privacy_mode, run_privacy),
            "client_store_content": limit if isinstance(limit, bool) else None,
            "content_readable": True if ev is None else bool(ev["response"]) and ev["protection"] in READABLE,
            "evidence": ({k: True for k in ("input", "response", "retrieval_context", "plan", "tool_calls")} if ev is None else evidence_flags(ev)),
            "unit": unit, "prompt_tokens": tokens}


def process(db_conn: Callable, ctx: JobContext, job: dict, now: datetime, *, store_factory: Optional[Callable] = None) -> Outcome:
    """Gate, reserve, judge and record one claimed job. Every exit writes the job's final state in this function (or a
    retry), never a silent drop. `db_conn()` yields a connection (context manager)."""
    unit, run_id, ws = job["metric"], job["run_id"], ctx.ws
    with db_conn() as conn:
        row = run_row(conn, ws, run_id)
        if row is None:
            finish(conn, job["job_id"], "skipped_no_content", "The run is no longer stored.", now=now)
            conn.commit()
            return Outcome(state="skipped_no_content", reason="The run is no longer stored.", charge=0.0, calls=0)
        client, run_privacy, _agent, _failed = row
        pre = _gate(_gate_facts(ctx, unit, client=client, run_privacy=run_privacy, ev=None, tokens=0))  # before any content is read
        if not pre["run"]:
            finish(conn, job["job_id"], pre["state"], pre["reason"], charge=0.0, now=now)
            conn.commit()
            return Outcome(state=pre["state"], reason=pre["reason"], charge=0.0, calls=0)
        ev = read_evidence(conn, ws, run_id)
        conn.commit()
    meta = next(m for m in ecov.metric_table()["metrics"] if m["unit"] == unit)
    chars = evidence_chars(ev, unit)
    tokens = _core.eval_coverage_prompt_tokens(chars, meta["rubric_chars"])
    g = _gate(_gate_facts(ctx, unit, client=client, run_privacy=run_privacy, ev=ev, tokens=tokens))
    if not g["run"]:
        with db_conn() as conn:
            finish(conn, job["job_id"], g["state"], g["reason"], charge=0.0, now=now)
            conn.commit()
        return Outcome(state=g["state"], reason=g["reason"], charge=0.0, calls=0)
    price = _core.eval_coverage_price_at(ctx.jvalues["judge_provider"], ctx.jvalues["judge_model"], *_prices(ctx), tokens)
    if price is None:
        with db_conn() as conn:
            finish(conn, job["job_id"], "failed", "judge price unknown", charge=0.0, now=now)
            conn.commit()
        return Outcome(state="failed", reason="judge price unknown", charge=0.0, calls=0)
    request = meta["calls"] * (tokens * price[0] / 1e6 + JUDGE_MAX_TOKENS * price[1] / 1e6)
    with db_conn() as conn:
        ok, why = reserve(conn, ws, job["job_id"], request, ctx.ceilings, now)
        if not ok:
            cap = ctx.ceilings[0] if why == "daily" else ctx.ceilings[1]
            reason = f"The {why} spend ceiling of ${cap:.2f} would be passed by this job (reserved ${request:.4f})."
            finish(conn, job["job_id"], "skipped_budget", reason, now=now)
            conn.commit()
            return Outcome(state="skipped_budget", reason=reason, charge=0.0, calls=0)
        conn.commit()  # the reservation is durable before any network call
    return _judge_and_record(db_conn, ctx, job, ev, client, unit, request, now, store_factory)


def _prices(ctx: JobContext) -> tuple:
    num = lambda n: float(ctx.jvalues[n]) if (ctx.jvalues.get(n) or "").strip() else None  # noqa: E731
    return num("judge_price_in"), num("judge_price_out")


def _judge_and_record(db_conn, ctx: JobContext, job: dict, ev: dict, client: str, unit: str, request: float, now: datetime,
                      store_factory: Optional[Callable]) -> Outcome:
    from context_compiler import eval_datasets as ed, eval_runner as er
    ws, run_id = ctx.ws, job["run_id"]
    ev_ws = ejs.eval_workspace(ws)
    day = now.strftime("%Y-%m-%d")
    eval_run = f"prod-{day}-j{job['job_id']}a{job['attempts']}"
    metrics = list(UNITS[unit])
    turns = ev["conversation"]
    if unit == "completeness" and len(turns) >= 2 and {t["role"] for t in turns} >= {"user", "assistant"}:
        metrics.append("conversation_completeness")
    try:
        judge = ctx.judge_factory(ctx.jvalues, ctx.environ, privacy_mode=_stricter(ctx.privacy_mode, "standard"))
    except ValueError as e:
        return _retry_or_fail(db_conn, ctx, job, str(e) or "judge_unavailable", 0.0, now, error="judge_unavailable")
    item = {"item_id": run_id, "input": ev["input"] or "(no user message stored)", "context": list(ev["context"]),
            "metadata": {"plan": ev["plan"] or None, "conversation": turns if len(turns) >= 2 else None}}
    out = {"output": ev["response"], "context": list(ev["context"]), "tool_calls": ev["tool_calls"]}
    ds = ed.from_items("production-async", [item], source="production")
    env = dict(ctx.environ)
    if not (env.get("CC_EVAL_MONTH_CAP_USD") or "").strip():
        env["CC_EVAL_MONTH_CAP_USD"] = str(ctx.ceilings[1] or 1e6)  # the pipeline's own ceilings govern its spend
    store = (store_factory or (lambda: er.PgStore(db_conn, workspace_id=ev_ws)))()
    cfg = er.EvalConfig(dataset=ds, target=lambda _it: out, judge=judge, metrics=metrics, workspace_id=ev_ws,
                        privacy_mode=_stricter(ctx.privacy_mode, "standard"), workspace_settings={"eval.judge_content": "on"},
                        budget_usd=request, env=env, run_id=eval_run, git_sha="", persist_dataset=False, store_outputs=False,
                        item_tags={run_id: {"trace_ref": run_id, "client": client, "agent": job["agent"]}}, target_label="production-async")
    spend, calls, err, billed = 0.0, 0, None, 0.0
    try:
        er.start_run(store, cfg)
        res = er.run(store, eval_run, cfg)
        spend, calls = float(res["spend_usd"]), int(res["calls"])
        scores = store.list_scores(eval_run)
        billed = sum(float(s.get("cost_usd") or 0.0) for s in scores)  # what the judge actually charged (an error reply charges nothing)
        bad = [s for s in scores if s["unscored"] and _transient(s.get("unscored_code"))]
        if res["status"] == "capped":
            return _finish_record(db_conn, job, "failed", "over_reservation: the judge call would cost more than reserved", spend, now)
        if bad:
            err = (bad[0].get("unscored_code") or "judge_network")[len("judge_"):]
    except Exception as e:  # a refusal or a store error: by type only, never with content
        code = getattr(e, "code", None) or type(e).__name__
        logger.warning("evaluation job %s failed: %s", job["job_id"], code)
        return _retry_or_fail(db_conn, ctx, job, str(code), spend, now, error="judge_unavailable" if code == "JudgeRefused" else "internal")
    if err:
        _drop_run(db_conn, ev_ws, eval_run)
        return _retry_or_fail(db_conn, ctx, job, err, billed, now, error=err)
    return _finish_record(db_conn, job, "done", "", spend, now, calls=calls)


def _transient(code: Optional[str]) -> bool:
    c = code or ""
    return c in TRANSIENT_CODES or (c.startswith("judge_http_5") and c[len("judge_http_"):].isdigit())


def _drop_run(db_conn, ev_ws: str, eval_run: str) -> None:
    """A failed attempt leaves no scores behind, so the retry scores the same cells."""
    with db_conn() as conn:
        conn.execute("DELETE FROM cc_eval_scores WHERE run_id = %s AND workspace_id = %s", (eval_run, ev_ws))
        conn.execute("DELETE FROM cc_eval_runs WHERE run_id = %s AND workspace_id = %s", (eval_run, ev_ws))
        conn.commit()


def _finish_record(db_conn, job: dict, state: str, reason: str, spend: float, now: datetime, calls: int = 0) -> Outcome:
    with db_conn() as conn:
        finish(conn, job["job_id"], state, reason, charge=spend, now=now)
        conn.commit()
    return Outcome(state=state, reason=reason, charge=spend, calls=calls)


def _retry_or_fail(db_conn, ctx: JobContext, job: dict, reason: str, spend: float, now: datetime, *, error: str) -> Outcome:
    r = json.loads(_core.eval_coverage_retry(job["attempts"], ctx.max_attempts, error, f"{ctx.ws}/{job['job_id']}"))
    with db_conn() as conn:
        if r["state"] == "queued":
            conn.execute("UPDATE cc_eval_jobs SET state = 'queued', claimed_until = NULL, next_attempt_at = %s, reason = %s, charge_usd = %s, "
                         "charged_at = CASE WHEN %s > 0 THEN COALESCE(charged_at, %s) ELSE NULL END WHERE job_id = %s",
                         (now + timedelta(seconds=r["delay_s"]), reason[:300], spend, spend, now, job["job_id"]))
        else:
            finish(conn, job["job_id"], r["state"], reason, charge=spend, now=now)
        conn.commit()
    return Outcome(state=r["state"], reason=reason, charge=spend, calls=0, error=error, outage=r["outage"], delay_s=r["delay_s"])
