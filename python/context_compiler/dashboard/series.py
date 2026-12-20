"""Time series and page summaries behind the Evaluation, Compression and Reliability pages and the Overview trends.

Every read is a light SQL aggregate bucketed in the database (hour for 24h and 7d, day for 30d). Each takes an optional
`scope` = (extra SQL " AND run_id IN (...)", params) naming a workspace's run set (shared mode); None = everything
(local mode, SQL unchanged). A bucket with no rows is absent, never zero-filled: a gap is "no data", not "0".
Nothing here invents a number: a metric with no recorded fact returns empty points.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from context_compiler.eval_scope import REAL_EVAL_SQL

#: range id -> (hours, bucket unit). Units are whitelisted: they are formatted into SQL.
RANGES = {"24h": (24, "hour"), "7d": (168, "hour"), "30d": (720, "day")}
METRICS = ("spend", "cache_hit", "latency", "errors", "tokens_saved", "evaluation", "overhead", "anomalies", "held")
# The last three are recorded facts (the proxy, the detector): absent until a row exists ("Not recorded yet").
# anomalies / held are counts per DAY whatever the range; overhead follows the range's bucket.

_EPOCH_MS = "(EXTRACT(EPOCH FROM date_trunc('{unit}', {col})) * 1000)::bigint"
#: The request's provider HTTP status, recorded on its `forward` step (detail.status); NULL when absent.
_STATUS = "CASE WHEN detail->>'status' ~ '^[0-9]{3}$' THEN (detail->>'status')::int END"

_LATENCY_SQL = """SELECT {b}, COUNT(latency_ms),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms),
       percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms),
       percentile_cont(0.99) WITHIN GROUP (ORDER BY latency_ms)
FROM cc_llm_usage WHERE created_at >= %(since)s AND latency_ms IS NOT NULL{run} GROUP BY 1 ORDER BY 1"""
#: Per bucket: requests that reached the forward stage, those the provider answered with >= 400 or that could not be
#: reached (action 'error'), and the 429s among them.
_ERRORS_SQL = """SELECT {b}, COUNT(DISTINCT request_id),
       COUNT(DISTINCT request_id) FILTER (WHERE action = 'error' OR {status} >= 400),
       COUNT(DISTINCT request_id) FILTER (WHERE {status} = 429)
FROM cc_trace_steps WHERE component = 'forward' AND created_at >= %(since)s{run} GROUP BY 1 ORDER BY 1"""
#: One row per request (the compression facts ride on one of its steps), then summed per bucket.
_SAVED_SQL = """SELECT {b}, COALESCE(SUM(saved), 0), COALESCE(SUM(usd), 0), COUNT(*) FROM (
    SELECT MIN(created_at) AS ts, MAX((detail->>'compression_tokens_saved')::bigint) AS saved,
           MAX((detail->>'compression_usd_saved')::float8) AS usd
    FROM cc_trace_steps WHERE created_at >= %(since)s AND detail ? 'compression_usd_saved'{run} GROUP BY request_id) x
GROUP BY 1 ORDER BY 1"""
#: What the proxy added per request (cc_llm_usage.proxy_overhead_ms). NULL and 0 are both "not recorded" and never counted.
_OVERHEAD_SQL = """SELECT {b}, COUNT(proxy_overhead_ms),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY proxy_overhead_ms),
       percentile_cont(0.95) WITHIN GROUP (ORDER BY proxy_overhead_ms)
FROM cc_llm_usage WHERE created_at >= %(since)s AND proxy_overhead_ms > 0{run} GROUP BY 1 ORDER BY 1"""
#: Anomalies per day: detections the detector raised (cc_anomalies), by the day of the window they describe (window_start,
#: the time the Incidents page lists and filters them by). Detections an expectation suppressed (suppressed_by set) are NOT
#: counted: they never open or join an incident, so these days sum to the anomaly count of the incidents.
_ANOMALIES_SQL = """SELECT {b}, COUNT(*) FROM cc_anomalies
WHERE window_start >= %(since)s AND suppressed_by IS NULL AND state <> 'suppressed'{run} GROUP BY 1 ORDER BY 1"""
#: Held requests per day: one cc_debug_holds row per request the proxy debug mode held and released.
_HELD_SQL = """SELECT {b}, COUNT(*), COALESCE(MAX(held_s), 0) FROM cc_debug_holds WHERE ts >= %(since)s{run} GROUP BY 1 ORDER BY 1"""
_EVAL_SQL = """SELECT {b}, COUNT(overall_score), AVG(overall_score) FROM cc_cbe_evaluations
WHERE timestamp >= %(since)s AND overall_score IS NOT NULL AND """ + REAL_EVAL_SQL + """{run} GROUP BY 1 ORDER BY 1"""

#: Evaluation page: totals, 5-bucket distribution, per-agent scores (lowest first).
_EVAL_TOTAL_SQL = """SELECT COUNT(overall_score), AVG(overall_score) FROM cc_cbe_evaluations
WHERE timestamp >= %(since)s AND overall_score IS NOT NULL AND """ + REAL_EVAL_SQL + """{run}"""
_EVAL_DIST_SQL = """SELECT width_bucket(overall_score, 0, 1.0000001, 5), COUNT(*) FROM cc_cbe_evaluations
WHERE timestamp >= %(since)s AND overall_score IS NOT NULL AND """ + REAL_EVAL_SQL + """{run} GROUP BY 1 ORDER BY 1"""
_EVAL_AGENTS_SQL = """SELECT agent_id, COUNT(overall_score), AVG(overall_score) FROM cc_cbe_evaluations
WHERE timestamp >= %(since)s AND overall_score IS NOT NULL AND """ + REAL_EVAL_SQL + """{run} GROUP BY agent_id ORDER BY AVG(overall_score) ASC, agent_id
LIMIT 20"""
_CALLS_SQL = "SELECT COUNT(*) FROM cc_llm_usage WHERE created_at >= %(since)s{run}"

#: Reliability page: outcomes by provider status class.
_STATUS_SQL = """SELECT {status}, action, COUNT(DISTINCT request_id) FROM cc_trace_steps
WHERE component = 'forward' AND created_at >= %(since)s{run} GROUP BY 1, 2"""
_TIMING_SQL = """SELECT COUNT(*),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (detail->'timing'->>'cc_pre_ms')::float8),
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (detail->'timing'->>'cc_pre_ms')::float8),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (detail->'timing'->>'upstream_ttfb_ms')::float8),
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (detail->'timing'->>'upstream_ttfb_ms')::float8)
FROM cc_trace_steps WHERE created_at >= %(since)s AND detail->'timing' ? 'upstream_ttfb_ms'{run}"""

#: Streams the provider answered below HTTP 400 that did not end `complete` (D13/D14: a stream succeeds only on
#: `cc_llm_usage.completion = 'complete'`; NULL, rows before the column or an old core, is unknown and never counted
#: either way; `blocked` is the proxy's own policy ending the stream, enforcement not failure; `client_gone` is the
#: client's choice). Each such request is already in the forward-step totals as a success: it moves to failed.
#: One row per request, bucketed by the FORWARD STEP's time (the same row and time the request totals count, so a
#: bucket's stream failures are always among its requests; the rollup path counts the same forward steps); the {run}
#: scope applies to the forward step's run_id. The usage lookup uses cc_llm_usage's request_id; the forward-step side
#: uses idx_trace_steps_request (cc_trace_steps(request_id, seq)).
_STREAM_FAIL_SQL = """SELECT {b}, COUNT(DISTINCT f.request_id) FROM cc_trace_steps f
WHERE f.component = 'forward' AND f.created_at >= %(since)s AND f.action <> 'error'
  AND ({fstatus} IS NULL OR {fstatus} < 400) AND f.request_id IS NOT NULL
  AND EXISTS (SELECT 1 FROM cc_llm_usage u WHERE u.request_id = f.request_id
              AND u.completion IN ('incomplete', 'failed')){run}
GROUP BY 1 ORDER BY 1"""

#: Compression page: tokens saved per agent (request-level facts, like _SAVED_SQL).
_SAVED_AGENT_SQL = """SELECT agent_id, COUNT(*), COALESCE(SUM(saved), 0), COALESCE(SUM(usd), 0) FROM (
    SELECT MAX(agent_id) AS agent_id, MAX((detail->>'compression_tokens_saved')::bigint) AS saved,
           MAX((detail->>'compression_usd_saved')::float8) AS usd
    FROM cc_trace_steps WHERE created_at >= %(since)s AND detail ? 'compression_usd_saved'{run} GROUP BY request_id) x
GROUP BY agent_id ORDER BY SUM(saved) DESC NULLS LAST LIMIT 11"""  # one over the shown 10: it tells the page the list was cut
BY_AGENT_SHOWN = 10


#: Compression page, "What compression could touch": the per-request scope records (numbers and fixed names only)
#: the proxy put on each usage_record row. The newest rows first; the sum is the core's.
_REACH_SQL = """SELECT detail->'compression_scope' FROM cc_trace_steps
WHERE created_at >= %(since)s AND component = 'usage_record' AND detail ? 'compression_scope'{run}
ORDER BY created_at DESC LIMIT %(limit)s"""
REACH_MAX_REQUESTS = 20000


def compression_reach(pool, range_id: str, scope: tuple | None = None) -> dict:
    """Bytes and estimated tokens of a window's requests by part (system, history, latest turn, tool results, tools,
    tool calls, images, other), before and after the compiler, split into what the compiler can touch and what it
    never sees, plus each step's applied / skipped / saved. The records are the proxy's; the summing is the core's
    (`compression_scope_aggregate`)."""
    from context_compiler import _core
    hours, _ = range_spec(range_id)
    run, rp = scope or ("", {})
    with pool.connection() as conn:
        rows = conn.execute(_fmt(_REACH_SQL, run=run),
                            {"since": _since(hours), **rp, "limit": REACH_MAX_REQUESTS + 1}).fetchall()
    records = [r[0] for r in rows[:REACH_MAX_REQUESTS] if isinstance(r[0], dict)]
    out = json.loads(_core.compression_scope_aggregate(json.dumps(records)))
    out.update(range=range_id, truncated=len(rows) > REACH_MAX_REQUESTS)
    with pool.connection() as conn:  # M of "N of M requests": every LLM call of the window (the records cover only some)
        out["window_requests"] = int(conn.execute("SELECT COUNT(*) FROM cc_llm_usage WHERE created_at >= %(since)s",
                                                  {"since": _since(hours)}).fetchone()[0])
    return out


def range_spec(range_id: str) -> tuple[int, str]:
    """(hours, unit) of a range id; ValueError for an unknown one."""
    if range_id not in RANGES:
        raise ValueError("range must be one of " + ", ".join(RANGES))
    return RANGES[range_id]


def _since(hours: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=hours)


def _f(x, nd=2):
    return None if x is None else round(float(x), nd)


def _fmt(sql: str, unit: str = "hour", col: str = "created_at", run: str = "") -> str:
    return sql.format(b=_EPOCH_MS.format(unit=unit, col=col), run=run, status=_STATUS)


def _span_hours(points: list) -> float | None:
    """Hours between the first bucket with data and now (how much history the series really covers)."""
    if not points:
        return None
    return round((datetime.now(timezone.utc).timestamp() * 1000 - points[0]["t"]) / 3_600_000, 1)


def _wrap(metric: str, range_id: str, unit: str, points: list, **extra) -> dict:
    return {"metric": metric, "range": range_id, "bucket": unit, "points": points, "span_hours": _span_hours(points), **extra}


def spend_points(spend_cells: dict) -> tuple[list, list]:
    """(spend points, cache-hit points) from priced per-bucket Spends keyed by an ISO bucket start."""
    spend, cache = [], []
    for k in sorted(spend_cells):
        s = spend_cells[k]
        t = int(datetime.fromisoformat(k).timestamp() * 1000)
        spend.append({"t": t, "value": round(float(s["cost_usd"]), 6), "requests": int(s["requests"])})
        total = s["input_tokens"] + s["cache_read_tokens"] + s["cache_write_tokens"]
        if total > 0:  # no input in the bucket: no hit rate, not 0
            cache.append({"t": t, "value": round(s["cache_read_tokens"] / total, 4), "requests": int(s["requests"])})
    return spend, cache


def _stream_failures(conn, since, unit, run, rp, buckets: bool):
    """{bucket ms: n} (buckets) or the total (not) of provider-OK requests whose stream ended incomplete or failed."""
    sql = _STREAM_FAIL_SQL.replace("{fstatus}", _STATUS.replace("detail", "f.detail")).replace(
        "{b}", _EPOCH_MS.format(unit=unit, col="f.created_at") if buckets else "0")
    sql = sql.replace("{run}", run)  # unqualified run_id: only cc_trace_steps is in this query's outer FROM
    try:
        rows = conn.execute(sql, {"since": since, **rp}).fetchall()
    except Exception as e:  # a database from before the completion column: nothing is known, nothing is counted
        if type(e).__name__ != "UndefinedColumn":
            raise
        conn.rollback()
        return {} if buckets else 0
    return {int(r[0]): int(r[1]) for r in rows} if buckets else sum(int(r[1]) for r in rows)


def _recorded_rows(conn, sql: str, p: dict) -> list:
    """The rows of a recorded-facts read, [] when its table or column does not exist yet (a database that has not had the
    schema applied: nothing is recorded, so nothing is shown)."""
    try:
        return conn.execute(sql, p).fetchall()
    except Exception as e:
        if type(e).__name__ not in ("UndefinedTable", "UndefinedColumn"):
            raise
        conn.rollback()
        return []


def series(pool, metric: str, range_id: str, scope: tuple | None = None, spend_cells=None, src=None) -> dict:
    """The points of one metric over a range. `spend_cells` (spend / cache_hit only): a callable
    (since, unit) -> {ISO bucket: priced Spend}, supplied by the dashboard (it owns the pricing)."""
    if metric not in METRICS:
        raise ValueError("metric must be one of " + ", ".join(METRICS))
    hours, unit = range_spec(range_id)
    since = _since(hours)
    run, rp = scope or ("", {})
    p = {"since": since, **rp}
    if metric in ("spend", "cache_hit"):
        spend, cache = spend_points(spend_cells(since, unit) if spend_cells else {})
        return _wrap(metric, range_id, unit, spend if metric == "spend" else cache, unit_of="usd" if metric == "spend" else "ratio")
    with pool.connection() as conn:
        if metric == "latency":
            rows = conn.execute(_fmt(_LATENCY_SQL, unit, run=run), p).fetchall()
            pts = [{"t": int(r[0]), "n": int(r[1]), "p50": _f(r[2], 0), "p95": _f(r[3], 0), "p99": _f(r[4], 0)} for r in rows]
            return _wrap(metric, range_id, unit, pts, unit_of="ms")
        if metric == "overhead":
            rows = _recorded_rows(conn, _fmt(_OVERHEAD_SQL, unit, run=run), p)
            pts = [{"t": int(r[0]), "n": int(r[1]), "p50": _f(r[2], 1), "p95": _f(r[3], 1)} for r in rows if int(r[1])]
            return _wrap(metric, range_id, unit, pts, unit_of="ms")
        if metric == "anomalies":
            rows = _recorded_rows(conn, _fmt(_ANOMALIES_SQL, "day", col="window_start", run=run), p)
            pts = [{"t": int(r[0]), "value": int(r[1])} for r in rows if int(r[1])]
            return _wrap(metric, range_id, "day", pts, unit_of="count", excludes="suppressed")
        if metric == "held":
            rows = _recorded_rows(conn, _fmt(_HELD_SQL, "day", col="ts", run=run), p)
            pts = [{"t": int(r[0]), "value": int(r[1]), "max_held_s": _f(r[2], 1)} for r in rows if int(r[1])]
            return _wrap(metric, range_id, "day", pts, unit_of="count")
        if metric == "errors":
            rows = src.errors(since, unit) if src is not None else None  # rollup + live tail (org-wide only)
            if rows is None:
                rows = conn.execute(_fmt(_ERRORS_SQL, unit, run=run), p).fetchall()
            sf = _stream_failures(conn, since, unit, run, rp, True)  # D13: a stream that did not complete is a failure
            pts = []
            for r in rows:
                n, http_failed = int(r[1]), int(r[2])
                if not n:
                    continue
                stream_failed = max(0, min(sf.get(int(r[0]), 0), n - http_failed))  # never more failures than requests
                failed = min(n, http_failed + stream_failed)
                pts.append({"t": int(r[0]), "requests": n, "failed": failed, "rate_limited": int(r[3]),
                            "stream_failed": stream_failed, "value": round(failed / n * 100, 2)})
            return _wrap(metric, range_id, unit, pts, unit_of="percent")
        if metric == "tokens_saved":
            rows = src.saved(since, unit) if src is not None else None
            if rows is None:
                rows = conn.execute(_fmt(_SAVED_SQL, unit, col="ts", run=run), p).fetchall()
            pts = [{"t": int(r[0]), "value": int(r[1]), "usd": round(float(r[2]), 6), "requests": int(r[3])} for r in rows]
            return _wrap(metric, range_id, unit, pts, unit_of="tokens")
        rows = conn.execute(_fmt(_EVAL_SQL, unit, col="timestamp", run=run), p).fetchall()
        pts = [{"t": int(r[0]), "n": int(r[1]), "value": _f(r[2], 4)} for r in rows if int(r[1])]
        return _wrap(metric, range_id, unit, pts, unit_of="score", estimate=True)


DIST_LABELS = ("0.0-0.2", "0.2-0.4", "0.4-0.6", "0.6-0.8", "0.8-1.0")


def evaluation(pool, range_id: str, scope: tuple | None = None) -> dict:
    """Runtime evaluation summary: mean score, scored X of Y calls, distribution, per-agent scores. All scores in
    cc_cbe_evaluations are CBE (deterministic, rule-based) estimates; no LLM-judge score is recorded."""
    hours, _ = range_spec(range_id)
    run, rp = scope or ("", {})
    p = {"since": _since(hours), **rp}
    with pool.connection() as conn:
        scored, avg = conn.execute(_fmt(_EVAL_TOTAL_SQL, run=run), p).fetchone()
        dist = conn.execute(_fmt(_EVAL_DIST_SQL, run=run), p).fetchall()
        agents = conn.execute(_fmt(_EVAL_AGENTS_SQL, run=run), p).fetchall()
        calls = conn.execute(_fmt(_CALLS_SQL, run=run), p).fetchone()[0]
    scored, calls = int(scored or 0), int(calls or 0)
    counts = [0] * 5
    for b, n in dist:
        counts[min(max(int(b), 1), 5) - 1] += int(n)
    return {"range": range_id, "estimate": True, "scored": scored, "calls": calls,
            "coverage_pct": round(min(scored, calls) / calls * 100, 1) if calls else 0.0,
            "avg_score": _f(avg, 4) if scored else None,
            "distribution": [{"label": l, "count": c} for l, c in zip(DIST_LABELS, counts)],
            "by_agent": [{"agent_id": r[0], "scored": int(r[1]), "avg_score": _f(r[2], 4)} for r in agents],
            "kinds": {"deterministic": scored, "judge": 0}}


def reliability(pool, range_id: str, scope: tuple | None = None, src=None) -> dict:
    """Provider outcomes over a range from the `forward` step: requests ok % = forwarded requests the provider
    answered below HTTP 400 and, for a stream, that ended `complete` (`cc_llm_usage.completion`, D13), over all
    forwarded requests. Timeouts and retries are not recorded (None, never 0)."""
    hours, _ = range_spec(range_id)
    run, rp = scope or ("", {})
    p = {"since": _since(hours), **rp}
    got = src.reliability(p["since"]) if src is not None else None  # rollup + live tail (org-wide only)
    if got is not None:
        rows, timing = got
    else:
        with pool.connection() as conn:
            rows = conn.execute(_fmt(_STATUS_SQL, run=run), p).fetchall()
            timing = conn.execute(_fmt(_TIMING_SQL, run=run), p).fetchone()
    with pool.connection() as conn:
        stream_failed = _stream_failures(conn, p["since"], "hour", run, rp, False)
    total = failed = unreachable = rate_limited = server = client = 0
    for status, action, n in rows:
        n = int(n)
        total += n
        if action == "error":
            unreachable += n
            failed += n
        elif status is not None and int(status) >= 400:
            failed += n
            if int(status) == 429:
                rate_limited += n
            elif int(status) >= 500:
                server += n
            else:
                client += n
    stream_failed = max(0, min(stream_failed, total - failed))  # never more failures than requests
    failed += stream_failed  # D13/D14: a stream the provider answered 200 but that did not complete is not a success
    t = timing if timing and timing[0] else None
    out = {"range": range_id, "requests": total, "failed": failed, "stream_failed": stream_failed, "unreachable": unreachable, "rate_limited": rate_limited,
            "server_errors": server, "client_errors": client,
            "ok_pct": round((total - failed) / total * 100, 2) if total else None,
            "error_pct": round(failed / total * 100, 2) if total else None,
            "retries": None, "timeouts": None,  # not recorded by the proxy
            "timing": None if t is None else {"requests": int(t[0]), "cc_pre_p50_ms": _f(t[1], 1), "cc_pre_p95_ms": _f(t[2], 1),
                                              "upstream_p50_ms": _f(t[3], 1), "upstream_p95_ms": _f(t[4], 1)}}
    if got is not None:  # percentiles come from the hourly histograms: approximate, and the answer is current to as_of
        if out["timing"] is not None:
            out["timing"]["approximate"] = True
        out["as_of"] = src.as_of()
    return out


def compression_by_agent(pool, range_id: str, scope: tuple | None = None, since: datetime | None = None, src=None) -> dict:
    """Tokens and dollars saved per agent (top 10), from the request-level compression facts. `since` replaces the
    range's start (a run or session scope reads the runs' whole life)."""
    hours, _ = range_spec(range_id)
    run, rp = scope or ("", {})
    since = since or _since(hours)
    rows = src.by_agent(since) if src is not None and since is not None else None
    if rows is None:
        with pool.connection() as conn:
            rows = conn.execute(_fmt(_SAVED_AGENT_SQL, run=run), {"since": since, **rp}).fetchall()
    cut = len(rows) > BY_AGENT_SHOWN
    return {"range": range_id, "truncated": cut, "shown": BY_AGENT_SHOWN,
            "by_agent": [{"agent_id": r[0] or "", "requests": int(r[1]), "tokens_saved": int(r[2]),
                          "usd_saved": round(float(r[3]), 6)} for r in rows[:BY_AGENT_SHOWN]]}


#: "Runs behind this figure" (GET /api/scope/runs-behind): per run, the recorded facts a scoped page figure is made of.
#: metric -> (SQL over run_id = ANY(%(ids)s::uuid[]) returning run_id then the named columns). Counts and averages only.
RUNS_BEHIND = {
    # Evaluation: the scored calls (cc_cbe_evaluations) and their mean score
    "evaluation": ("""SELECT run_id, COUNT(overall_score), AVG(overall_score) FROM cc_cbe_evaluations
WHERE run_id = ANY(%(ids)s::uuid[]) AND overall_score IS NOT NULL AND """ + REAL_EVAL_SQL + """ GROUP BY run_id""", ("scored", "avg_score")),
    # Reliability: requests that reached the forward stage and those the provider failed (>= 400) or could not be reached
    "reliability": ("""SELECT run_id, COUNT(DISTINCT request_id),
       COUNT(DISTINCT request_id) FILTER (WHERE action = 'error' OR {status} >= 400)
FROM cc_trace_steps WHERE component = 'forward' AND run_id = ANY(%(ids)s::uuid[]) GROUP BY run_id""".replace("{status}", _STATUS),
                    ("requests", "failed")),
    # Quality and Context analytics (classic): the telemetry packets, their mean quality and the content tokens removed
    "telemetry": ("""SELECT run_id, COUNT(*), AVG(quality_score), COALESCE(SUM(input_tokens - output_tokens), 0) FROM cc_telemetry
WHERE run_id = ANY(%(ids)s::uuid[]) GROUP BY run_id""", ("packets", "avg_quality", "tokens_saved")),
    # Insights: the provider calls (cc_llm_usage) and their input / output tokens
    "usage": ("""SELECT run_id, COUNT(*), COALESCE(SUM(input_tokens + cache_read_tokens + cache_write_tokens), 0),
       COALESCE(SUM(output_tokens), 0) FROM cc_llm_usage WHERE run_id = ANY(%(ids)s::uuid[]) GROUP BY run_id""",
              ("calls", "input_tokens", "output_tokens")),
}
