"""Hourly rollup of cc_trace_steps: the writer (refresh job, backfill) and the reader (Overview parts and the series
that share its scans).

Why: the Overview ran about nine statements over the whole window, each sorting COUNT(DISTINCT request_id) over up to
900k rows (14 s at 30d). The rollup keeps one row per (hour, component, ...) so a 30-day window reads about a
hundred thousand small rows instead.

Exactness: a request is counted in the hour of its FIRST step, so distinct request counts add across hours. A window
is cut by the core (`rollup_plan`) into a LIVE head (requests that started before the first whole rolled hour), the
rolled hours, and a LIVE tail (requests that started after the last rolled hour), so the answer is current to now.
Each request is in exactly one part, so the parts add up exactly. Percentiles are read from a log-scale histogram and
are approximate (marked). The forward and timing facts are bucketed by the hour of the step itself.

The rollup tables are install-wide aggregates (rls.TENANCY: platform). Reads go through the system connection and
only for an org-wide view: local mode, or an org admin of a one-organization install. The workspace-filtered Overview
(`_workspace_overview`) does not use them.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger("context_compiler.dashboard.rollup")

#: pg advisory lock held by the one replica that refreshes / backfills.
LOCK_KEY = 0x43435231
#: Closed hours are rolled once they ended this long ago (late rows are re-rolled for `REROLL_HOURS` more hours).
GRACE_S = 120
REROLL_HOURS = 3
REFRESH_S = 300
STATEMENT_TIMEOUT_MS = 20000
HOUR = timedelta(hours=1)
NULL_STATE = chr(1)  # a sub-stage with no state, stored as this so the primary key stays NOT NULL

#: Bump when a rollup statement changes what an hour row means. Hours rolled under an older revision hold the old
#: value until `reroll` rewrites them (rev 2: stage dollars count applied steps only, like the tokens; rev 3: the per-request facts table).
ROLLUP_REV = 3
_REV_EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc)

TABLES = ("requests", "stage", "action", "decision", "substage", "saved", "forward", "forward_hour", "timing", "facts")


def _sql_list(names) -> str:
    return ", ".join("'" + n + "'" for n in names)


def facts_sql(steps: str = "cc_trace_steps", where: str = "TRUE") -> str:
    """Per-request facts of the requests that ran inside a run, from the trace steps: sent (not stopped by the guard),
    warned / blocked (a protective stage warned or blocked it) and errors (a stage failed), and the compression the
    request carried (tokens, dollars). The same rules `runs.run_delta` applies when it increments the cc_runs counters,
    but counted for the requests IN the window, not the lifetime of the runs that touched it. Returns one row: sent, warned, blocked, errors, comp_tokens, comp_usd."""
    from context_compiler.runs import GUARD_COMPONENTS, OBSERVE_COMPONENTS
    guard = _sql_list(GUARD_COMPONENTS + ("content_moderation",))
    skip = _sql_list(GUARD_COMPONENTS + OBSERVE_COMPONENTS)
    return f"""SELECT COUNT(*) FILTER (WHERE NOT gb), COUNT(*) FILTER (WHERE w), COUNT(*) FILTER (WHERE b),
              COUNT(*) FILTER (WHERE e), COALESCE(SUM(tok) FILTER (WHERE NOT gb), 0),
              COALESCE(SUM(usd) FILTER (WHERE NOT gb), 0)::float8
       FROM (SELECT t.request_id,
                    BOOL_OR(t.component IN ({guard}) AND t.action = 'blocked') AS gb,
                    BOOL_OR(t.action = 'warned' AND t.component NOT IN ({skip})) AS w,
                    BOOL_OR(t.action = 'blocked' AND t.component NOT IN ({skip})) AS b,
                    BOOL_OR(t.action = 'error') AS e,
                    COALESCE(MAX((t.detail->>'compression_tokens_saved')::bigint), 0) AS tok,
                    MAX((t.detail->>'compression_usd_saved')::float8) AS usd
             FROM {steps} t WHERE {where} GROUP BY t.request_id HAVING BOOL_OR(t.run_id IS NOT NULL)) x"""



def _core():
    from context_compiler import _core
    return _core


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _spec() -> dict:
    return json.loads(_core().rollup_hist_spec())


def hist_sql(expr: str) -> str:
    """SQL bucket of a numeric expression: the same formula as the core's `hist_bucket`."""
    s = _spec()
    return (f"LEAST({s['buckets'] - 1}, GREATEST(0, FLOOR(LN(GREATEST(({expr})::float8, {s['min']}) / {s['min']}) "
            f"/ LN({s['ratio']}))))::int")


_STATUS = "CASE WHEN detail->>'status' ~ '^[0-9]{3}$' THEN (detail->>'status')::int END"


# ── schema ──────────────────────────────────────────────────────────────────
def schema_block() -> str:
    text = (Path(__file__).resolve().parent.parent / "metrics" / "schema.sql").read_text(encoding="utf-8")
    m = re.search(r"-- BEGIN trace rollup.*?-- END trace rollup", text, re.S)
    if not m:
        raise RuntimeError("schema.sql has no trace rollup block")
    return m.group(0)


def ensure_schema(conn) -> None:
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    conn.execute(schema_block())
    conn.commit()


# ── state ───────────────────────────────────────────────────────────────────
def read_state(conn) -> dict:
    rows = conn.execute("SELECT name, at FROM cc_trace_rollup_state").fetchall()
    conn.rollback()
    return {n: a for n, a in rows}


def _set_state(conn, name: str, at: datetime, how: str) -> None:
    fn = {"max": "GREATEST", "min": "LEAST", "set": ""}[how]
    upd = f"{fn}(cc_trace_rollup_state.at, EXCLUDED.at)" if fn else "EXCLUDED.at"
    conn.execute(f"INSERT INTO cc_trace_rollup_state (name, at) VALUES (%s, %s) "
                 f"ON CONFLICT (name) DO UPDATE SET at = {upd}", (name, at))


# ── writer ──────────────────────────────────────────────────────────────────
_R = "FROM _cc_roll_t t"  # the steps of the hour's requests, copied once (roll_hour)
_MASK = "regexp_replace({c}, '[0-9][0-9.,:]*', '#', 'g')"


def _hour_statements() -> list:
    pre = hist_sql("(detail->'timing'->>'cc_pre_ms')::float8")
    up = hist_sql("(detail->'timing'->>'upstream_ttfb_ms')::float8")
    win = "created_at >= %(h0)s AND created_at < %(h1)s"
    timing_where = f"{win} AND detail->'timing' ? 'upstream_ttfb_ms'"
    return [
        f"""INSERT INTO cc_trace_rollup_requests SELECT %(h0)s, COUNT(DISTINCT t.request_id),
              COUNT(DISTINCT t.request_id) FILTER (WHERE t.action = 'error'),
              COUNT(DISTINCT t.request_id) FILTER (WHERE t.run_id IS NULL) {_R}""",
        f"""INSERT INTO cc_trace_rollup_stage SELECT %(h0)s, t.component, COUNT(DISTINCT t.request_id),
              COUNT(DISTINCT t.request_id) FILTER (WHERE t.action <> 'skipped'),
              COALESCE(SUM(t.tokens_before) FILTER (WHERE t.action = 'applied'), 0),
              COALESCE(SUM(t.tokens_after) FILTER (WHERE t.action = 'applied'), 0),
              COALESCE(SUM((t.detail->>'usd_saved')::float8) FILTER (WHERE t.action = 'applied'), 0),
              COUNT(DISTINCT t.request_id) FILTER (WHERE t.action IN ('applied', 'warned', 'blocked')),
              COUNT(DISTINCT t.request_id) FILTER (WHERE t.action = 'error') {_R} GROUP BY t.component""",
        f"""INSERT INTO cc_trace_rollup_action SELECT %(h0)s, t.component, t.action, COUNT(DISTINCT t.request_id)
              {_R} GROUP BY t.component, t.action""",
        f"""INSERT INTO cc_trace_rollup_decision SELECT %(h0)s, t.component, t.action, {_MASK.format(c='t.decision')},
              MAX(t.decision), COUNT(DISTINCT t.request_id) {_R} WHERE t.decision <> ''
              GROUP BY t.component, t.action, {_MASK.format(c='t.decision')}""",
        f"""INSERT INTO cc_trace_rollup_substage SELECT %(h0)s, s.key, COALESCE(s.value->>'state', chr(1)),
              {_MASK.format(c="COALESCE(s.value->>'note', '')")}, MAX(s.value->>'note'), COUNT(DISTINCT t.request_id)
              {_R} CROSS JOIN LATERAL jsonb_each(CASE WHEN jsonb_typeof(t.detail->'stages') = 'object'
                                                      THEN t.detail->'stages' ELSE '{{}}'::jsonb END) s
              WHERE t.component IN ('provider_policy', 'response_scan', 'recording')
              GROUP BY s.key, COALESCE(s.value->>'state', chr(1)), {_MASK.format(c="COALESCE(s.value->>'note', '')")}""",
        f"""INSERT INTO cc_trace_rollup_saved SELECT %(h0)s, date_trunc('hour', ts), COALESCE(agent, ''), COUNT(*),
              COALESCE(SUM(saved), 0), COALESCE(SUM(usd), 0) FROM (
                SELECT MIN(t.created_at) AS ts, MAX(t.agent_id) AS agent,
                       MAX((t.detail->>'compression_tokens_saved')::bigint) AS saved,
                       MAX((t.detail->>'compression_usd_saved')::float8) AS usd
                {_R} WHERE t.detail ? 'compression_usd_saved' GROUP BY t.request_id) x
              GROUP BY date_trunc('hour', ts), COALESCE(agent, '')""",
        f"""INSERT INTO cc_trace_rollup_forward SELECT %(h0)s, COALESCE({_STATUS}, -1), action, COUNT(DISTINCT request_id)
              FROM cc_trace_steps WHERE component = 'forward' AND {win} GROUP BY COALESCE({_STATUS}, -1), action""",
        f"""INSERT INTO cc_trace_rollup_forward_hour SELECT %(h0)s, COUNT(DISTINCT request_id),
              COUNT(DISTINCT request_id) FILTER (WHERE action = 'error' OR {_STATUS} >= 400),
              COUNT(DISTINCT request_id) FILTER (WHERE {_STATUS} = 429)
              FROM cc_trace_steps WHERE component = 'forward' AND {win}""",
        "INSERT INTO cc_trace_rollup_facts SELECT %(h0)s, f.* FROM (" + facts_sql("_cc_roll_t") + ") f",
        f"""INSERT INTO cc_trace_rollup_timing SELECT %(h0)s, COUNT(*),
              COALESCE((SELECT jsonb_object_agg(b::text, c) FROM (SELECT {pre} AS b, COUNT(*) AS c FROM cc_trace_steps
                        WHERE {timing_where} AND detail->'timing'->>'cc_pre_ms' IS NOT NULL GROUP BY 1) q), '{{}}'::jsonb),
              COALESCE((SELECT jsonb_object_agg(b::text, c) FROM (SELECT {up} AS b, COUNT(*) AS c FROM cc_trace_steps
                        WHERE {timing_where} AND detail->'timing'->>'upstream_ttfb_ms' IS NOT NULL GROUP BY 1) q), '{{}}'::jsonb)
              FROM cc_trace_steps WHERE {timing_where}""",
    ]


def roll_hour(conn, h0: datetime, timeout_ms: int = STATEMENT_TIMEOUT_MS) -> None:
    """Replace the rollup rows of the hour starting at `h0`, in one transaction (idempotent: running it again on the
    same rows writes the same rows). Reads the raw steps only."""
    p = {"h0": h0, "h1": h0 + HOUR}
    try:
        conn.execute("SELECT set_config('statement_timeout', %s, true)", (str(int(timeout_ms)),))
        for t in TABLES:
            conn.execute(f"DELETE FROM cc_trace_rollup_{t} WHERE hour = %s", (h0,))
        conn.execute("""CREATE TEMP TABLE _cc_roll_r ON COMMIT DROP AS
            SELECT DISTINCT s.request_id FROM cc_trace_steps s
            WHERE s.created_at >= %(h0)s AND s.created_at < %(h1)s
              AND NOT EXISTS (SELECT 1 FROM cc_trace_steps p WHERE p.request_id = s.request_id AND p.created_at < %(h0)s)""", p)
        conn.execute("ANALYZE _cc_roll_r")  # so the next statement probes the request index instead of scanning
        conn.execute("""CREATE TEMP TABLE _cc_roll_t ON COMMIT DROP AS
            SELECT t.* FROM cc_trace_steps t WHERE t.request_id IN (SELECT request_id FROM _cc_roll_r)""")
        for sql in _hour_statements():
            conn.execute(sql, p)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def refresh_once(conn, now: Optional[datetime] = None, reroll: int = REROLL_HOURS, grace_s: int = GRACE_S) -> dict:
    """Roll the closed hours after the watermark and re-roll the last `reroll` ones (late rows). Holds the advisory
    lock, so only one replica refreshes; returns {"skipped": True} when another holds it."""
    now = now or datetime.now(timezone.utc)
    got = conn.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,)).fetchone()[0]
    conn.rollback()
    if not got:
        return {"skipped": True, "hours": 0}
    try:
        ensure_schema(conn)
        st = read_state(conn)
        wm = st.get("watermark")
        if wm is None and st.get("rollup_rev") is None:  # a new rollup: every hour is written under the current rules
            _set_state(conn, "rollup_rev", _REV_EPOCH + timedelta(seconds=ROLLUP_REV), "set")
            conn.commit()
        hours = _core().rollup_pending_hours(_ms(now), None if wm is None else _ms(wm), int(reroll), int(grace_s * 1000))
        for ms in hours:
            h = _dt(ms)
            roll_hour(conn, h)
            _set_state(conn, "watermark", h + HOUR, "max")
            _set_state(conn, "covered_from", h, "min")
            _set_state(conn, "refreshed_at", now, "set")
            conn.commit()
        return {"skipped": False, "hours": len(hours)}
    finally:
        conn.rollback()
        conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
        conn.commit()


def backfill(conn, chunk_hours: int = 6, timeout_ms: int = STATEMENT_TIMEOUT_MS, now: Optional[datetime] = None,
             progress: Optional[Callable[[str], None]] = None, floor: Optional[datetime] = None) -> dict:
    """One-time rebuild of the rollup from the oldest raw step to the covered range, newest chunk first, so the
    covered range stays contiguous after every chunk. Reads the source in hour chunks, each statement under a timeout;
    never writes the source. Re-running it is harmless."""
    t0 = time.monotonic()
    out = refresh_once(conn, now)  # makes sure there is a covered range at the recent end
    if out.get("skipped"):
        return {"skipped": True, "hours": 0, "seconds": 0.0}
    got = conn.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,)).fetchone()[0]
    conn.rollback()
    if not got:
        return {"skipped": True, "hours": 0, "seconds": 0.0}
    try:
        st = read_state(conn)
        covered = st.get("covered_from")
        oldest = conn.execute("SELECT MIN(created_at) FROM cc_trace_steps").fetchone()[0]
        conn.rollback()
        if covered is None or oldest is None:
            return {"skipped": False, "hours": 0, "seconds": round(time.monotonic() - t0, 2)}
        lo = max(oldest, floor) if floor else oldest
        chunks = _core().rollup_chunks(_ms(lo), _ms(covered), int(chunk_hours))
        done = 0
        for a, b in reversed(chunks):
            for ms in range(b - 3_600_000, a - 1, -3_600_000):
                roll_hour(conn, _dt(ms), timeout_ms)
                done += 1
            _set_state(conn, "covered_from", _dt(a), "min")
            conn.commit()
            if progress:
                progress(f"rolled {_dt(a).isoformat()} .. {_dt(b).isoformat()}")
        if floor is None:  # reached the oldest raw step: windows reaching back past it are fully covered
            _set_state(conn, "backfill_complete", datetime.now(timezone.utc), "set")
            conn.commit()
        return {"skipped": False, "hours": done, "seconds": round(time.monotonic() - t0, 2)}
    finally:
        conn.rollback()
        conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
        conn.commit()


def stored_rev(conn) -> int:
    """The revision the stored hours were last rewritten under (0 = never recorded)."""
    at = read_state(conn).get("rollup_rev")
    return 0 if at is None else int((at - _REV_EPOCH).total_seconds())


def reroll(conn, since: datetime, until: Optional[datetime] = None, timeout_ms: int = STATEMENT_TIMEOUT_MS,
           progress: Optional[Callable[[str], None]] = None) -> dict:
    """Rewrite the already-rolled hours in [since, until) with the current statements (after a ROLLUP_REV bump).
    Reads cc_trace_steps, writes only the rollup tables; idempotent. Operator command:
        python -c "from datetime import *; from context_compiler.dashboard import rollup as r; import psycopg, os;
        c = psycopg.connect(os.environ['CC_DB_URL']); r.reroll(c, datetime.now(timezone.utc) - timedelta(days=30))"
    Once it covers the whole rolled range (since <= covered_from) the revision is recorded."""
    st = read_state(conn)
    cov, wm = st.get("covered_from"), st.get("watermark")
    if cov is None or wm is None:
        return {"hours": 0}
    lo = max(since.replace(minute=0, second=0, microsecond=0), cov)
    hi = min(until or wm, wm)
    h, done = lo, 0
    while h < hi:
        roll_hour(conn, h, timeout_ms)
        done += 1
        h += HOUR
        if progress and done % 24 == 0:
            progress(f"rerolled to {h.isoformat()}")
    if since <= cov and hi >= wm:
        _set_state(conn, "rollup_rev", _REV_EPOCH + timedelta(seconds=ROLLUP_REV), "set")
        conn.commit()
    return {"hours": done}


def refresh_loop(conn_cm: Callable[[], Any], stop: threading.Event, interval_s: float = REFRESH_S) -> None:
    """Background thread body of the dashboard: refresh now, then every `interval_s`. Never raises."""
    while not stop.is_set():
        try:
            with conn_cm() as conn:
                r = refresh_once(conn)
                if r.get("hours"):
                    logger.info("trace rollup refreshed %d hours", r["hours"])
        except Exception as e:  # the dashboard works without a rollup (the reads fall back to the raw rows)
            logger.warning("trace rollup refresh failed: %s", type(e).__name__)
        stop.wait(interval_s)


def start_refresh_thread(conn_cm: Callable[[], Any], interval_s: Optional[float] = None) -> threading.Event:
    stop = threading.Event()
    every = interval_s if interval_s is not None else float(os.environ.get("CC_ROLLUP_REFRESH_S", REFRESH_S) or REFRESH_S)
    threading.Thread(target=refresh_loop, args=(conn_cm, stop, every), daemon=True, name="trace-rollup").start()
    return stop


# ── reader ──────────────────────────────────────────────────────────────────
def enabled() -> bool:
    return os.environ.get("CC_ROLLUP", "1") not in ("0", "false", "off")


def plan_for(conn, since: datetime, now: Optional[datetime] = None) -> Optional[dict]:
    """The core's plan for a window, or None when the rollup cannot serve it (no tables, nothing rolled, or the
    rolled range does not reach the window)."""
    now = now or datetime.now(timezone.utc)
    st = read_state(conn)
    wm, cov = st.get("watermark"), st.get("covered_from")
    if cov is not None and "backfill_complete" in st:
        cov = min(cov, since)  # the backfill reached the oldest raw step: nothing exists before covered_from
    plan = json.loads(_core().rollup_plan(json.dumps({
        "since_ms": _ms(since), "now_ms": _ms(now),
        "covered_from_ms": None if cov is None else _ms(cov), "watermark_ms": None if wm is None else _ms(wm)})))
    return plan if plan["mode"] == "rollup" else None


def _live_ids(conn, plan: dict, since: datetime) -> list:
    """The requests read live: those that started before the first rolled hour (head, with a step in the window) and
    those that started after the last rolled hour (tail)."""
    rf, rt = _dt(plan["rollup_from_ms"]), _dt(plan["rollup_to_ms"])
    ids = set()
    if since < rf:
        ids.update(str(r[0]) for r in conn.execute(
            "SELECT DISTINCT request_id FROM cc_trace_steps WHERE created_at >= %s AND created_at < %s", (since, rf)))
    ids.update(str(r[0]) for r in conn.execute(
        """SELECT DISTINCT s.request_id FROM cc_trace_steps s WHERE s.created_at >= %(rt)s AND NOT EXISTS
           (SELECT 1 FROM cc_trace_steps p WHERE p.request_id = s.request_id AND p.created_at < %(rt)s)""", {"rt": rt}))
    return sorted(ids)


def overview_parts(conn, since: datetime, now: Optional[datetime] = None) -> Optional[dict]:
    """What query_overview needs from the trace steps, from the rollup plus the live parts; None when the rollup
    cannot serve the window (the caller reads the raw rows as before). Keys: requests, errors, unattributed,
    components (as _stage_row), actions, decisions (as _decision_row), substages, as_of."""
    from context_compiler.dashboard import server as S
    now = now or datetime.now(timezone.utc)
    plan = plan_for(conn, since, now)
    if plan is None:
        return None
    rf, rt = _dt(plan["rollup_from_ms"]), _dt(plan["rollup_to_ms"])
    w = {"rf": rf, "rt": rt}
    rq = _live_ids(conn, plan, since)
    lp = {"since": since, "rq": rq}
    where = "AND request_id = ANY(%(rq)s::uuid[])"
    # live parts (empty id list: nothing to read)
    live_counts = (0, 0, 0)
    live_stage, live_act = [], []
    if rq:
        live_counts = conn.execute(
            """SELECT COUNT(DISTINCT request_id), COUNT(DISTINCT request_id) FILTER (WHERE action = 'error'),
                      COUNT(DISTINCT request_id) FILTER (WHERE run_id IS NULL)
               FROM cc_trace_steps WHERE created_at >= %(since)s AND request_id = ANY(%(rq)s::uuid[])""", lp).fetchone()
        live_stage = conn.execute(S.STAGE_STATS_SQL.format(where=where), lp).fetchall()
        live_act = conn.execute(S.STAGE_ACTIONS_SQL.format(where=where), lp).fetchall()

    facts = None
    if stored_rev(conn) >= 3:  # hours rolled before the facts table existed hold no facts: the caller reads the steps
        lf = conn.execute(facts_sql(where="t.created_at >= %(since)s AND t.request_id = ANY(%(rq)s::uuid[])"), lp).fetchone() if rq else (0,) * 6
        rf_ = conn.execute("""SELECT COALESCE(SUM(sent), 0), COALESCE(SUM(warned), 0), COALESCE(SUM(blocked), 0),
                                     COALESCE(SUM(errors), 0), COALESCE(SUM(comp_tokens), 0), COALESCE(SUM(comp_usd), 0)
                              FROM cc_trace_rollup_facts WHERE hour >= %(rf)s AND hour < %(rt)s""", w).fetchone()
        facts = tuple(float(a) + float(b) if i == 5 else int(a) + int(b) for i, (a, b) in enumerate(zip(rf_, lf)))
    ro = conn.execute("""SELECT COALESCE(SUM(requests), 0), COALESCE(SUM(error_requests), 0),
                                COALESCE(SUM(unattributed_requests), 0) FROM cc_trace_rollup_requests
                         WHERE hour >= %(rf)s AND hour < %(rt)s""", w).fetchone()
    r_stage = conn.execute("""SELECT component, SUM(requests), SUM(fired), SUM(tokens_before), SUM(tokens_after), SUM(usd),
                                     SUM(acted), SUM(errors) FROM cc_trace_rollup_stage
                              WHERE hour >= %(rf)s AND hour < %(rt)s GROUP BY component""", w).fetchall()
    r_act = conn.execute("""SELECT component, action, SUM(requests) FROM cc_trace_rollup_action
                            WHERE hour >= %(rf)s AND hour < %(rt)s GROUP BY component, action""", w).fetchall()
    # decision texts and sub-stage notes: the rollup rows and the live rows are merged and ranked IN SQL, so "the
    # latest wording" (MAX over text) and the top 5 use the database's own collation, exactly as the direct query
    mask = _MASK.format(c="decision")
    live_dec_sql = (f"""SELECT component, action, {mask} AS grp, MAX(decision) AS text, COUNT(DISTINCT request_id) AS requests
                        FROM cc_trace_steps WHERE created_at >= %(since)s AND decision <> '' {where}
                        GROUP BY component, action, {mask}""") if rq else ""
    union_dec = (" UNION ALL " + live_dec_sql) if rq else ""
    dec_rows = conn.execute(f"""SELECT component, action, text, n FROM (
        SELECT component, action, MAX(text) AS text, SUM(requests) AS n,
               ROW_NUMBER() OVER (PARTITION BY component, action ORDER BY SUM(requests) DESC, MAX(text)) AS rn
        FROM (SELECT component, action, grp, text, requests FROM cc_trace_rollup_decision
              WHERE hour >= %(rf)s AND hour < %(rt)s{union_dec}) u GROUP BY component, action, grp) t
        WHERE rn <= 5""", {**w, **lp}).fetchall()
    nmask = _MASK.format(c="COALESCE(note, '')")
    live_sub_sql = (f"""SELECT key AS stage, COALESCE(state, chr(1)) AS state, {nmask} AS grp, note, n AS requests
                        FROM ({S.SUBSTAGE_SQL.format(where=where)}) l(key, state, n, note)""") if rq else ""
    union_sub = (" UNION ALL " + live_sub_sql) if rq else ""
    sub_rows = conn.execute(f"""SELECT stage, state, SUM(requests), MAX(note) FROM (
        SELECT stage, state, grp, note, requests FROM cc_trace_rollup_substage
        WHERE hour >= %(rf)s AND hour < %(rt)s{union_sub}) u GROUP BY stage, state, grp""", {**w, **lp}).fetchall()
    conn.rollback()

    requests, errors, unattributed = (int(ro[i]) + int(live_counts[i] or 0) for i in range(3))
    comps: dict = {}
    for r in list(r_stage) + list(live_stage):
        c = comps.setdefault(r[0], [0, 0, 0, 0, 0.0, 0, 0])
        for i, v in enumerate(r[1:]):
            c[i] += float(v) if i == 4 else int(v)
    components = [S._stage_row((k, *v)) for k, v in comps.items()]
    acts: dict = {}
    for r in list(r_act) + list(live_act):
        acts[(r[0], r[1])] = acts.get((r[0], r[1]), 0) + int(r[2])
    actions = [(c, a, n) for (c, a), n in acts.items()]
    decisions = [S._decision_row(r) for r in dec_rows]
    substages = [(k, None if st == NULL_STATE else st, int(n), note) for k, st, n, note in sub_rows]
    return {"requests": requests, "errors": errors, "unattributed": unattributed, "components": components,
            "actions": actions, "decisions": decisions, "substages": substages, "facts": facts,
            "as_of": _core().readcache_as_of(plan["as_of_ms"]),
            "rolled_through": _core().readcache_as_of(plan["rolled_through_ms"])}


# ── series that share the Overview's scans ──────────────────────────────────
def _epoch(unit: str, col: str) -> str:
    assert unit in ("hour", "day")
    return f"(EXTRACT(EPOCH FROM date_trunc('{unit}', {col})) * 1000)::bigint"


def _parts(conn, since: datetime, now: Optional[datetime] = None):
    """(plan, rf, rt) of a window, or None when the rollup cannot serve it."""
    now = now or datetime.now(timezone.utc)
    plan = plan_for(conn, since, now)
    if plan is None:
        return None
    return plan, _dt(plan["rollup_from_ms"]), _dt(plan["rollup_to_ms"])


def errors_rows(conn, since: datetime, unit: str) -> Optional[list]:
    """Rows (bucket ms, requests, failed, rate limited) of the errors series, as series._ERRORS_SQL returns them."""
    got = _parts(conn, since)
    if got is None:
        return None
    _plan, rf, rt = got
    acc: dict = {}

    def add(rows):
        for b, a, f, l in rows:
            e = acc.setdefault(int(b), [0, 0, 0])
            e[0] += int(a)
            e[1] += int(f)
            e[2] += int(l)
    add(conn.execute(f"""SELECT {_epoch(unit, 'hour')}, SUM(requests), SUM(failed), SUM(rate_limited)
                         FROM cc_trace_rollup_forward_hour WHERE hour >= %s AND hour < %s GROUP BY 1""", (rf, rt)))
    live = f"""SELECT {_epoch(unit, 'created_at')}, COUNT(DISTINCT request_id),
                 COUNT(DISTINCT request_id) FILTER (WHERE action = 'error' OR {_STATUS} >= 400),
                 COUNT(DISTINCT request_id) FILTER (WHERE {_STATUS} = 429)
               FROM cc_trace_steps WHERE component = 'forward' AND created_at >= %s AND created_at < %s GROUP BY 1"""
    if since < rf:
        add(conn.execute(live, (since, rf)))
    add(conn.execute(live, (rt, datetime.now(timezone.utc) + timedelta(days=1))))
    conn.rollback()
    return [(b, *acc[b]) for b in sorted(acc)]


def saved_rows(conn, since: datetime, unit: str) -> Optional[list]:
    """Rows (bucket ms, saved, usd, requests) of the tokens_saved series, as series._SAVED_SQL returns them."""
    got = _parts(conn, since)
    if got is None:
        return None
    plan, rf, rt = got
    acc: dict = {}

    def add(rows):
        for b, sv, usd, n in rows:
            e = acc.setdefault(int(b), [0, 0.0, 0])
            e[0] += int(sv)
            e[1] += float(usd)
            e[2] += int(n)
    add(conn.execute(f"""SELECT {_epoch(unit, 'bucket_hour')}, SUM(saved), SUM(usd), SUM(requests)
                         FROM cc_trace_rollup_saved WHERE hour >= %s AND hour < %s GROUP BY 1""", (rf, rt)))
    rq = _live_ids(conn, plan, since)
    if rq:
        add(conn.execute(f"""SELECT {_epoch(unit, 'ts')}, COALESCE(SUM(saved), 0), COALESCE(SUM(usd), 0), COUNT(*) FROM (
            SELECT MIN(created_at) AS ts, MAX((detail->>'compression_tokens_saved')::bigint) AS saved,
                   MAX((detail->>'compression_usd_saved')::float8) AS usd
            FROM cc_trace_steps WHERE created_at >= %(since)s AND detail ? 'compression_usd_saved'
              AND request_id = ANY(%(rq)s::uuid[]) GROUP BY request_id) x GROUP BY 1""", {"since": since, "rq": rq}))
    conn.rollback()
    return [(b, *acc[b]) for b in sorted(acc)]


def saved_by_agent_rows(conn, since: datetime) -> Optional[list]:
    """Rows (agent, requests, saved, usd), top 11 by saved (one over the 10 shown), as series._SAVED_AGENT_SQL returns them."""
    got = _parts(conn, since)
    if got is None:
        return None
    plan, rf, rt = got
    acc: dict = {}

    def add(rows):
        for a, n, sv, usd in rows:
            e = acc.setdefault(a, [0, 0, 0.0])
            e[0] += int(n)
            e[1] += int(sv)
            e[2] += float(usd)
    add(conn.execute("""SELECT agent_id, SUM(requests), SUM(saved), SUM(usd) FROM cc_trace_rollup_saved
                        WHERE hour >= %s AND hour < %s GROUP BY agent_id""", (rf, rt)))
    rq = _live_ids(conn, plan, since)
    if rq:
        add(conn.execute("""SELECT agent_id, COUNT(*), COALESCE(SUM(saved), 0), COALESCE(SUM(usd), 0) FROM (
            SELECT MAX(agent_id) AS agent_id, MAX((detail->>'compression_tokens_saved')::bigint) AS saved,
                   MAX((detail->>'compression_usd_saved')::float8) AS usd
            FROM cc_trace_steps WHERE created_at >= %(since)s AND detail ? 'compression_usd_saved'
              AND request_id = ANY(%(rq)s::uuid[]) GROUP BY request_id) x GROUP BY agent_id""", {"since": since, "rq": rq}))
    conn.rollback()
    top = sorted(acc.items(), key=lambda kv: (-kv[1][1], kv[0]))[:11]
    return [(a, *v) for a, v in top]


def reliability_rows(conn, since: datetime):
    """((status, action, requests) rows, timing row) as series.reliability reads them. The timing row is
    (steps, cc_pre p50, cc_pre p95, upstream p50, upstream p95) from histograms: approximate."""
    got = _parts(conn, since)
    if got is None:
        return None
    _plan, rf, rt = got
    far = datetime.now(timezone.utc) + timedelta(days=1)
    groups: dict = {}
    pre: dict = {}
    up: dict = {}
    for r in conn.execute("""SELECT status, action, SUM(requests) FROM cc_trace_rollup_forward
                             WHERE hour >= %s AND hour < %s GROUP BY status, action""", (rf, rt)).fetchall():
        k = (None if r[0] == -1 else int(r[0]), r[1])
        groups[k] = groups.get(k, 0) + int(r[2])
    steps = int(conn.execute("SELECT COALESCE(SUM(steps), 0) FROM cc_trace_rollup_timing WHERE hour >= %s AND hour < %s",
                             (rf, rt)).fetchone()[0])
    for a, b in conn.execute("SELECT pre_hist, upstream_hist FROM cc_trace_rollup_timing WHERE hour >= %s AND hour < %s",
                             (rf, rt)).fetchall():
        for src, dst in ((a, pre), (b, up)):
            for k, c in (src or {}).items():
                dst[int(k)] = dst.get(int(k), 0) + int(c)
    ranges = ([(since, rf)] if since < rf else []) + [(rt, far)]
    for lo, hi in ranges:
        for st, act, n in conn.execute(f"""SELECT {_STATUS}, action, COUNT(DISTINCT request_id) FROM cc_trace_steps
                WHERE component = 'forward' AND created_at >= %s AND created_at < %s GROUP BY 1, 2""", (lo, hi)).fetchall():
            k = (None if st is None else int(st), act)
            groups[k] = groups.get(k, 0) + int(n)
        w = "created_at >= %s AND created_at < %s AND detail->'timing' ? 'upstream_ttfb_ms'"
        steps += int(conn.execute(f"SELECT COUNT(*) FROM cc_trace_steps WHERE {w}", (lo, hi)).fetchone()[0])
        for field, dst in (("cc_pre_ms", pre), ("upstream_ttfb_ms", up)):
            bexpr = hist_sql(f"(detail->'timing'->>'{field}')::float8")
            for b, c in conn.execute(f"""SELECT {bexpr}, COUNT(*) FROM cc_trace_steps
                    WHERE {w} AND detail->'timing'->>'{field}' IS NOT NULL GROUP BY 1""", (lo, hi)).fetchall():
                dst[int(b)] = dst.get(int(b), 0) + int(c)
    conn.rollback()
    qs = json.dumps([0.5, 0.95])
    p_pre = json.loads(_core().rollup_hist_quantiles(json.dumps({str(k): v for k, v in pre.items()}), qs))
    p_up = json.loads(_core().rollup_hist_quantiles(json.dumps({str(k): v for k, v in up.items()}), qs))
    return [(st, act, n) for (st, act), n in groups.items()], (steps, p_pre[0], p_pre[1], p_up[0], p_up[1])


class Src:
    """The rollup as series.py and query_overview see it: each method returns rows shaped like the SQL's, or None
    (rollup cannot serve the window, or failed: the caller reads the raw rows)."""

    def __init__(self, conn_cm: Callable[[], Any]):
        self._cm = conn_cm

    def _run(self, fn, *a):
        try:
            with self._cm() as conn:
                return fn(conn, *a)
        except Exception as e:
            logger.warning("trace rollup read failed, using the raw rows: %s", type(e).__name__)
            return None

    def errors(self, since, unit):
        return self._run(errors_rows, since, unit)

    def saved(self, since, unit):
        return self._run(saved_rows, since, unit)

    def by_agent(self, since):
        return self._run(saved_by_agent_rows, since)

    def reliability(self, since):
        return self._run(reliability_rows, since)

    def overview(self, since):
        return self._run(overview_parts, since)

    @staticmethod
    def as_of() -> str:
        return _core().readcache_as_of(int(time.time() * 1000))


_single_org_cache: dict = {}


def single_org(db) -> bool:
    """True when the install has only the default organization (so an org admin's view is the whole install)."""
    hit = _single_org_cache.get(id(db))
    if hit and time.monotonic() - hit[0] < 60:
        return hit[1]
    from context_compiler import catalog
    try:
        with db.rollup_connection() as conn:
            other = conn.execute("SELECT 1 FROM cc_workspaces WHERE org_id <> %s LIMIT 1", (catalog.ORG_DEFAULT,)).fetchone()
            conn.rollback()
        ok = other is None
    except Exception:
        ok = False
    _single_org_cache[id(db)] = (time.monotonic(), ok)
    return ok


def src_for(db, runs_filter: Optional[dict]) -> Optional[Src]:
    """The rollup source for an ORG-WIDE read (runs_filter None): local mode, or an org admin of a one-organization
    install. None for the workspace-filtered path, a member, a multi-organization install, or CC_ROLLUP=0."""
    if runs_filter is not None or not enabled() or not hasattr(db, "rollup_connection"):
        return None
    from context_compiler.dashboard.scope import current_scope
    s = current_scope()
    if s is not None and not s.get("all"):
        if s.get("org_wide") is not True or not single_org(db):
            return None
    return Src(db.rollup_connection)
