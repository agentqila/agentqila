"""Best-effort backfill: map data recorded before runs existed onto runs.

Each conversation span becomes a run (run_id = runs.fallback_run_id(conversation key)); its run
spans, in start order, are its turns. Fact rows get run_id/turn_seq through the span they were
recorded on; trace steps without a span through their conversation key. cc_runs rows are computed
once (ON CONFLICT DO NOTHING). Only rows whose run_id IS NULL are touched: safe to re-run. Order: fact
rows, then cc_runs rows, then cc_spans last, so a run that fails part way leaves NULL spans and is resumed
by the next run.
Rows it cannot place stay NULL ("unattributed" on the Overview page).
Compression columns of the rows it inserts (and of orphan repairs) come from the runs' trace rows (_compression:
exact totals where the trace recorded them, else the per-component approximation); fill_compression fills
them on existing rows that still have all three at 0.
Only conversations with at least one span still at run_id IS NULL are considered (a conversation recorded
live already has its run); a run's totals cover only its spans (run_id NULL or the run itself). Every
conversation considered gets its cc_runs row, even with no requests (older data recorded before usage
tracking: requests = 0, turns from its spans), so no attributed row is left without a run. Cache misses use the live rule: cache_write > cache_read on a request
that is not the run's first request on that model (llm_usage cold start).

Live rows are never merged (controller ruling P11): if the proxy already created the cc_runs row for a
conversation's run id, the backfill leaves that row's totals alone (adding old totals could double count)
and only attributes the old fact rows to it. Such runs are reported as ``runs_already_present`` (the row
existed before this call: made by the live proxy or by an earlier backfill; the two are not told apart);
their pre-run history therefore stays out of the run's totals.

Limits: a live request on a fallback run id can race the backfill (the live row may appear between the
existence check and the insert; ON CONFLICT DO NOTHING keeps it, so only that run's old totals are lost).
turn_seq is the direct parent turn only: spans nested deeper than one level under a run span, and the
conversation span itself, get run_id but keep turn_seq NULL.

Safety: only INSERT (cc_runs) and UPDATE ... SET run_id/turn_seq WHERE run_id IS NULL; never DELETE,
TRUNCATE or DROP of real tables. Each batch is its own transaction with ``SET LOCAL lock_timeout``.
apply=False (the default of the CLI) only counts.

Result keys: runs (conversations considered), runs_created (would be / were inserted), runs_already_present, one count per fact table
(rows attributed, or that would be), cc_runs (rows inserted), unattributed_<table> (rows still NULL).
"""
from __future__ import annotations

import json
from collections import defaultdict
from typing import Any, Iterable, Optional

from context_compiler.runs import fallback_run_id, title_of

#: Fact tables joined to runs through span_id: (table, has a BIGSERIAL id to batch on).
_SPAN_FACTS = (("cc_telemetry", True), ("cc_llm_usage", True), ("cc_cbe_evaluations", True),
               ("cc_guardrail_events", True), ("cc_ask_first_events", True), ("cc_trace_steps", True),
               ("cc_prompt_usage", False))

_INSERT_RUN = """INSERT INTO cc_runs (run_id, client, provider, title, model, models, started_at, ended_at,
    requests, turns, input_tokens, cache_read_tokens, cache_write_tokens, cache_write_1h_tokens, output_tokens,
    cost_usd, cache_misses, miss_cost_usd, warned, blocked, errors, compression_tokens_saved,
    compression_tokens_added, compression_usd_saved, compression_approx_requests)
VALUES (%(run_id)s, %(client)s, %(provider)s, %(title)s, %(model)s, %(models)s::jsonb, %(started_at)s,
    %(ended_at)s, %(requests)s, %(turns)s, %(input_tokens)s, %(cache_read_tokens)s, %(cache_write_tokens)s,
    %(cache_write_1h_tokens)s, %(output_tokens)s, %(cost_usd)s, %(cache_misses)s, %(miss_cost_usd)s,
    %(warned)s, %(blocked)s, %(errors)s, %(compression_tokens_saved)s, %(compression_tokens_added)s,
    %(compression_usd_saved)s, %(compression_approx_requests)s)
ON CONFLICT (run_id) DO NOTHING"""


_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
_RUN_CHUNK = 500


def _prepare(conn: Any, only: Optional[list]) -> list:
    convs = [r[0] for r in conn.execute(
        """SELECT DISTINCT conversation_id FROM cc_spans WHERE kind = 'conversation' AND conversation_id <> ''
           AND (%(only)s::text[] IS NULL OR conversation_id = ANY(%(only)s::text[]))
           AND EXISTS (SELECT 1 FROM cc_spans u WHERE u.conversation_id = cc_spans.conversation_id
                       AND u.run_id IS NULL)""", {"only": only})]
    conn.execute("DROP TABLE IF EXISTS pg_temp.bf_conv")
    conn.execute("DROP TABLE IF EXISTS pg_temp.bf_span")
    conn.execute("CREATE TEMP TABLE bf_conv (conversation_id TEXT PRIMARY KEY, run_id UUID NOT NULL)")
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO bf_conv VALUES (%s, %s)", [(c, fallback_run_id(c)) for c in convs])
    conn.execute("""CREATE TEMP TABLE bf_span AS
        WITH turns AS (
            SELECT s.span_id, m.run_id,
                   ROW_NUMBER() OVER (PARTITION BY s.conversation_id ORDER BY s.start_time, s.span_id)::int AS turn_seq
            FROM cc_spans s JOIN bf_conv m ON m.conversation_id = s.conversation_id WHERE s.kind = 'run')
        SELECT span_id, run_id, turn_seq FROM turns
        UNION ALL
        SELECT s.span_id, m.run_id, t.turn_seq FROM cc_spans s
        JOIN bf_conv m ON m.conversation_id = s.conversation_id
        LEFT JOIN turns t ON t.span_id = s.parent_span_id
        WHERE s.kind IS DISTINCT FROM 'run'""")
    conn.execute("CREATE INDEX ON bf_span (span_id)")
    conn.execute("DROP TABLE IF EXISTS pg_temp.bf_seq")
    conn.execute("""CREATE TEMP TABLE bf_seq AS SELECT span_id, ROW_NUMBER() OVER (ORDER BY span_id)::bigint AS n
                    FROM (SELECT DISTINCT span_id FROM bf_span) d""")
    conn.execute("CREATE INDEX ON bf_seq (span_id)")
    conn.commit()
    return convs


def _batched(conn: Any, table: str, sql: str, batch: int, key: str = "t.id", seq: bool = False) -> int:
    """Run `sql` (an UPDATE ... WHERE run_id IS NULL) over key ranges, one transaction per range.
    Ranges are over the table's id, or (seq) over the 1..N numbering of bf_seq for tables with no id."""
    if seq:
        lo, hi = conn.execute("SELECT MIN(n), MAX(n) FROM bf_seq").fetchone()
    else:
        lo, hi = conn.execute(f"SELECT MIN(id), MAX(id) FROM {table} WHERE run_id IS NULL").fetchone()
    if lo is None:
        return 0
    n = 0
    for start in range(int(lo), int(hi) + 1, batch):
        conn.execute(_LOCK_TIMEOUT)
        n += conn.execute(sql + f" AND {key} BETWEEN %s AND %s", (start, start + batch - 1)).rowcount
        conn.commit()
    return n


def _conv_spans(conn: Any, run_ids: list) -> dict:
    """run id -> (started, ended, turns) over the conversation's spans still NULL or on the run itself."""
    return {str(r[0]): r[1:] for r in conn.execute(
        """SELECT m.run_id, MIN(s.start_time), MAX(COALESCE(s.end_time, s.start_time)),
                  COUNT(*) FILTER (WHERE s.kind = 'run')
           FROM cc_spans s JOIN bf_conv m ON m.conversation_id = s.conversation_id
           WHERE m.run_id = ANY(%(ids)s::uuid[]) AND (s.run_id IS NULL OR s.run_id = m.run_id)
           GROUP BY m.run_id""", {"ids": run_ids})}


def _run_rows(conn: Any, run_ids: list, spans: Optional[dict] = None) -> list:
    """cc_runs rows for `run_ids` from their attributed fact rows. `spans`: run id -> (started, ended,
    turns); default: the backfill's conversation spans. A run missing from `spans` gets no row. A run with
    no requests (older data recorded before usage tracking) still gets one, with requests = 0."""
    from context_compiler.llm_usage import is_miss, priced_cost
    p = {"ids": run_ids}
    if spans is None:
        spans = _conv_spans(conn, run_ids)
    usage = defaultdict(list)
    for rid, model, inp, cr, cw, cw1h, out in conn.execute(
            """SELECT run_id, model, input_tokens, cache_read_tokens, cache_write_tokens, cache_write_1h_tokens,
                      output_tokens FROM cc_llm_usage WHERE run_id = ANY(%(ids)s::uuid[])
               ORDER BY run_id, created_at""", p):
        usage[str(rid)].append((model or "", int(inp), int(cr), int(cw), int(cw1h or 0), int(out)))
    flags = {str(r[0]): r[1:] for r in conn.execute(
        """SELECT run_id, COUNT(DISTINCT request_id) FILTER (WHERE action = 'warned'),
                  COUNT(DISTINCT request_id) FILTER (WHERE action = 'blocked'),
                  COUNT(DISTINCT request_id) FILTER (WHERE action = 'error'), COUNT(DISTINCT request_id)
           FROM cc_trace_steps WHERE run_id = ANY(%(ids)s::uuid[]) GROUP BY run_id""", p)}
    policy = {str(r[0]): (r[1] or "", r[2] or "") for r in conn.execute(
        """SELECT DISTINCT ON (run_id) run_id, detail->>'client', detail->>'provider' FROM cc_trace_steps
           WHERE run_id = ANY(%(ids)s::uuid[]) AND component = 'provider_policy' ORDER BY run_id, created_at""", p)}
    comp = _compression(conn, run_ids)
    titles = {str(r[0]): r[1] for r in conn.execute(
        """SELECT DISTINCT ON (t.run_id) t.run_id, c.original_text FROM cc_telemetry t
           JOIN cc_content c ON c.packet_id = t.packet_id
           WHERE t.run_id = ANY(%(ids)s::uuid[]) AND t.source_type = 'llm_call'
             AND t.source_name IN ('user_message', 'user')
           ORDER BY t.run_id, t.timestamp""", p)}
    rows = []
    for rid in run_ids:
        if rid not in spans:
            continue
        start, end, turns = spans[rid]
        tot = dict.fromkeys(("input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens",
                             "output_tokens"), 0)
        cost = miss_cost = 0.0
        misses, models = 0, {}
        for model, inp, cr, cw, cw1h, out in usage.get(rid, []):
            pc = priced_cost(model, inp, out, cr, cw, cw1h)  # unpriced: 0, never the default (plan 2026-11-08)
            c = 0.0 if pc is None else pc["cost"]
            cost += c
            for k, v in zip(tot, (inp, cr, cw, cw1h, out)):
                tot[k] += v
            first_for_model = model not in models  # cold start on this model: never a miss
            models[model] = models.get(model, 0) + 1
            if not first_for_model and is_miss({"cache_read_tokens": cr, "cache_write_tokens": cw}):
                misses += 1
                miss_cost += c
        warned, blocked, errors, traced = flags.get(rid, (0, 0, 0, 0))
        requests = max(len(usage.get(rid, [])), int(traced or 0))
        client, provider = policy.get(rid, ("", ""))
        # The live path's title (Rust cc_runs::text::title): reminders stripped, secrets and PII redacted one-way.
        title = title_of({"role": "user", "content": titles.get(rid) or ""})[:200]
        rows.append({"run_id": rid, "client": client[:32], "provider": provider[:32], "title": title,
                     "model": max(models, key=models.get)[:100] if models else "", "models": json.dumps(models),
                     "started_at": start, "ended_at": end,
                     "requests": requests, "turns": int(turns or 0), **tot,
                     "cost_usd": cost, "cache_misses": misses, "miss_cost_usd": miss_cost,
                     "warned": int(warned or 0), "blocked": int(blocked or 0), "errors": int(errors or 0),
                     **_comp_cols(comp.get(rid))})
    return rows


#: Per request of the runs: the exact compression totals recorded on its usage_record/compiler trace row
#: (traces written since they existed), and the approximation for older traces: the sum of the content
#: components' applied tokens_before - tokens_after (each piece's stages chain, so their deltas add up to
#: tokens in - tokens out per changed piece; pieces that grew are not visible there, so added = 0).
_COMPRESSION_SQL = """SELECT run_id, request_id,
       MAX((detail->>'compression_tokens_saved')::bigint) FILTER (WHERE detail ? 'compression_tokens_saved'),
       MAX((detail->>'compression_tokens_added')::bigint) FILTER (WHERE detail ? 'compression_tokens_added'),
       MAX((detail->>'compression_usd_saved')::float8) FILTER (WHERE detail ? 'compression_usd_saved'),
       COALESCE(SUM(GREATEST(tokens_before - tokens_after, 0))
                FILTER (WHERE action = 'applied' AND component = ANY(%(comps)s::text[])), 0)
FROM cc_trace_steps WHERE run_id = ANY(%(ids)s::uuid[]) GROUP BY run_id, request_id"""


def _compression(conn: Any, run_ids: list) -> dict:
    """run id -> (tokens saved, tokens added, est. $ saved, approximated requests) from its trace rows. A
    request without exact totals (traced before compression tracking) is estimated from its component rows,
    counted in `approximated requests`, and priced at its own blended input price (its cc_llm_usage row by
    request_id, trace.blended_input_price); without such a usage row its $ is 0, as for live requests with
    no usage."""
    from context_compiler.trace import blended_input_price
    from context_compiler.trace_content import CONTENT_COMPONENTS
    p = {"ids": run_ids, "comps": list(CONTENT_COMPONENTS)}
    reqs = conn.execute(_COMPRESSION_SQL, p).fetchall()
    if not reqs:
        return {}
    by_req: dict = {}
    for rid, req, model, inp, cr, cw, cw1h in conn.execute(
            """SELECT run_id, request_id, model, input_tokens, cache_read_tokens, cache_write_tokens,
                      cache_write_1h_tokens FROM cc_llm_usage WHERE run_id = ANY(%(ids)s::uuid[])""", p):
        u = {"model": model or "", "input_tokens": int(inp or 0), "cache_read_tokens": int(cr or 0),
             "cache_write_tokens": int(cw or 0), "cache_write_1h_tokens": int(cw1h or 0)}
        if req is not None:
            by_req[str(req)] = u
    out: dict = {}
    for rid, req, ex_saved, ex_added, ex_usd, approx in reqs:
        rid = str(rid)
        estimated = 0
        if ex_saved is not None:
            saved, added, usd = int(ex_saved or 0), int(ex_added or 0), float(ex_usd or 0.0)
        else:
            saved, added = int(approx or 0), 0
            usd = saved * blended_input_price(by_req.get(str(req)))  # 0.0 without a usage row
            estimated = 1 if saved else 0
        t = out.setdefault(rid, [0, 0, 0.0, 0])
        t[0] += saved
        t[1] += added
        t[2] += usd
        t[3] += estimated
    return {k: tuple(v) for k, v in out.items()}


def _comp_cols(c) -> dict:
    saved, added, usd, approx = c or (0, 0, 0.0, 0)
    return {"compression_tokens_saved": int(saved), "compression_tokens_added": int(added),
            "compression_usd_saved": float(usd), "compression_approx_requests": int(approx)}


_TRACE_BY_CONV_COUNT = """SELECT COUNT(*) FROM cc_trace_steps t JOIN bf_conv c ON t.conversation_id = c.conversation_id
                          WHERE t.run_id IS NULL AND t.span_id IS NULL"""


def _existing_runs(conn: Any, run_ids: list) -> set:
    if not run_ids:
        return set()
    return {str(r[0]) for r in conn.execute("SELECT run_id FROM cc_runs WHERE run_id = ANY(%s::uuid[])",
                                            (run_ids,))}


def _split_runs(conn: Any, stats: dict, convs: list) -> None:
    ids = [fallback_run_id(c) for c in convs]
    skipped = len(_existing_runs(conn, ids))
    stats["runs_created"] = len(ids) - skipped
    stats["runs_already_present"] = skipped


def _unattributed(conn: Any, stats: dict, would: Optional[dict]) -> None:
    """Rows still without a run: all NULL rows, minus (dry run) the ones this run would attribute."""
    for table in ("cc_spans",) + tuple(t for t, _ in _SPAN_FACTS):
        n = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE run_id IS NULL").fetchone()[0]
        stats[f"unattributed_{table}"] = max(0, n - (would[table] if would else 0))


def backfill(conn: Any, conversation_ids: Optional[Iterable[str]] = None, batch: int = 50_000,
             apply: bool = True) -> dict:
    """Map rows with run_id IS NULL to runs. apply=False only counts what would change."""
    only = list(conversation_ids) if conversation_ids is not None else None
    convs = _prepare(conn, only)
    stats = {"runs": len(convs)}
    if not apply:
        stats["cc_spans"] = conn.execute("""SELECT COUNT(*) FROM cc_spans t JOIN bf_span m ON t.span_id = m.span_id
                                            WHERE t.run_id IS NULL""").fetchone()[0]
        for table, _ in _SPAN_FACTS:
            stats[table] = conn.execute(f"""SELECT COUNT(*) FROM {table} t JOIN bf_span m ON t.span_id = m.span_id
                                            WHERE t.run_id IS NULL""").fetchone()[0]
        stats["cc_trace_steps"] += conn.execute(_TRACE_BY_CONV_COUNT).fetchone()[0]
        _split_runs(conn, stats, convs)
        _unattributed(conn, stats, stats)
        conn.rollback()
        return stats
    # cc_spans are attributed last: a span still at run_id NULL marks its conversation as not done, so a
    # backfill that fails part way (e.g. lock_timeout) is picked up again by the next run.
    for table, has_id in _SPAN_FACTS:
        if has_id:
            stats[table] = _batched(conn, table, f"""UPDATE {table} t SET run_id = m.run_id, turn_seq = m.turn_seq
                FROM bf_span m WHERE t.span_id = m.span_id AND t.run_id IS NULL""", batch)
        else:
            stats[table] = _batched(conn, table, f"""UPDATE {table} t SET run_id = m.run_id, turn_seq = m.turn_seq
                FROM bf_span m JOIN bf_seq q ON q.span_id = m.span_id
                WHERE t.span_id = m.span_id AND t.run_id IS NULL""", batch, key="q.n", seq=True)
    stats["cc_trace_steps"] += _batched(
        conn, "cc_trace_steps", """UPDATE cc_trace_steps t SET run_id = c.run_id FROM bf_conv c
           WHERE t.run_id IS NULL AND t.span_id IS NULL AND t.conversation_id = c.conversation_id""", batch)
    _split_runs(conn, stats, convs)
    inserted = 0
    new_ids = [fallback_run_id(c) for c in convs]
    live = _existing_runs(conn, new_ids)
    new_ids = [r for r in new_ids if r not in live]
    for i in range(0, len(new_ids), _RUN_CHUNK):
        rows = _run_rows(conn, new_ids[i:i + _RUN_CHUNK])
        conn.execute(_LOCK_TIMEOUT)
        for row in rows:
            inserted += conn.execute(_INSERT_RUN, row).rowcount
        conn.commit()
    stats["cc_runs"] = stats["runs_created"] = inserted
    stats["cc_spans"] = _batched(conn, "cc_spans", """UPDATE cc_spans t SET run_id = m.run_id FROM bf_span m
                                 WHERE t.span_id = m.span_id AND t.run_id IS NULL""", batch)
    _unattributed(conn, stats, None)
    conn.commit()
    return stats


#: Fact tables and their time column (for an orphan run's start/end and its last activity).
_FACT_TIME = (("cc_telemetry", "timestamp"), ("cc_llm_usage", "created_at"), ("cc_cbe_evaluations", "timestamp"),
              ("cc_guardrail_events", "timestamp"), ("cc_ask_first_events", "created_at"),
              ("cc_trace_steps", "created_at"), ("cc_prompt_usage", "last_used"))
#: An orphan with activity this recent may be a live run whose cc_runs row is still queued: left alone.
ORPHAN_IDLE_S = 900


def repair_orphans(conn: Any, run_ids: Optional[Iterable[str]] = None, apply: bool = True,
                   idle_s: int = ORPHAN_IDLE_S) -> dict:
    """Insert cc_runs rows for run ids found in cc_spans or a fact table with no cc_runs row (left by the
    old 0-request skip), computed from their attributed rows. ON CONFLICT DO NOTHING; runs with activity in
    the last `idle_s` seconds are skipped (``orphans_recent``). apply=False only counts.

    Result keys: orphan_runs (found and idle), orphans_recent, orphans_repaired (inserted, or would be)."""
    only = [str(r) for r in run_ids] if run_ids is not None else None
    p = {"only": only}
    found: set = set()
    for table in ("cc_spans",) + tuple(t for t, _ in _FACT_TIME):
        found.update(str(r[0]) for r in conn.execute(
            f"""SELECT DISTINCT t.run_id FROM {table} t WHERE t.run_id IS NOT NULL
                AND (%(only)s::uuid[] IS NULL OR t.run_id = ANY(%(only)s::uuid[]))
                AND NOT EXISTS (SELECT 1 FROM cc_runs r WHERE r.run_id = t.run_id)""", p))
    ids = sorted(found)
    span: dict = {}
    if ids:
        q = {"ids": ids}
        bounds: dict = {}

        def widen(rid, lo, hi):
            if lo is None:
                return
            a, b = bounds.get(rid, (lo, hi))
            bounds[rid] = (min(a, lo), max(b, hi))

        turns = {}
        for rid, lo, hi, n in conn.execute(
                """SELECT run_id, MIN(start_time), MAX(COALESCE(end_time, start_time)),
                          COUNT(*) FILTER (WHERE kind = 'run')
                   FROM cc_spans WHERE run_id = ANY(%(ids)s::uuid[]) GROUP BY run_id""", q):
            widen(str(rid), lo, hi)
            turns[str(rid)] = int(n or 0)
        for table, col in _FACT_TIME:
            for rid, lo, hi in conn.execute(f"""SELECT run_id, MIN({col}), MAX({col}) FROM {table}
                                                WHERE run_id = ANY(%(ids)s::uuid[]) GROUP BY run_id""", q):
                widen(str(rid), lo, hi)
        now = conn.execute("SELECT NOW() - make_interval(secs => %s)", (int(idle_s),)).fetchone()[0]
        span = {rid: (lo, hi, turns.get(rid, 0)) for rid, (lo, hi) in bounds.items() if hi < now}
    idle = [rid for rid in ids if rid in span]
    stats = {"orphan_runs": len(idle), "orphans_recent": len(ids) - len(idle), "orphans_repaired": 0}
    if not apply:
        stats["orphans_repaired"] = len(idle)
        conn.rollback()
        return stats
    for i in range(0, len(idle), _RUN_CHUNK):
        chunk = idle[i:i + _RUN_CHUNK]
        rows = _run_rows(conn, chunk, {rid: span[rid] for rid in chunk})
        conn.execute(_LOCK_TIMEOUT)
        for row in rows:
            stats["orphans_repaired"] += conn.execute(_INSERT_RUN, row).rowcount
        conn.commit()
    conn.commit()
    return stats


_FILL_CANDIDATES_SQL = """SELECT r.run_id FROM cc_runs r
WHERE r.compression_tokens_saved = 0 AND r.compression_tokens_added = 0 AND r.compression_usd_saved = 0
  AND r.ended_at < NOW() - make_interval(secs => %(idle)s)
  AND (%(only)s::uuid[] IS NULL OR r.run_id = ANY(%(only)s::uuid[]))
  AND EXISTS (SELECT 1 FROM cc_trace_steps t WHERE t.run_id = r.run_id)
ORDER BY r.run_id"""
_FILL_UPDATE_SQL = """UPDATE cc_runs SET compression_tokens_saved = %(compression_tokens_saved)s,
    compression_tokens_added = %(compression_tokens_added)s, compression_usd_saved = %(compression_usd_saved)s,
    compression_approx_requests = %(compression_approx_requests)s
WHERE run_id = %(run_id)s::uuid AND compression_tokens_saved = 0 AND compression_tokens_added = 0
  AND compression_usd_saved = 0"""


def fill_compression(conn: Any, run_ids: Optional[Iterable[str]] = None, apply: bool = False,
                     idle_s: int = ORPHAN_IDLE_S) -> dict:
    """Fill the compression columns of existing cc_runs rows from their trace rows (_compression): only rows
    where all three are still 0 and trace rows exist, idle for `idle_s` seconds (a run whose deltas may still
    be queued is left alone). The UPDATE re-checks the zeros, so the pass is idempotent. apply=False (the
    default) only counts. Writes only those three columns and compression_approx_requests.

    Runs that span the deploy of compression tracking (live deltas already made them non-zero) are not
    candidates: their requests traced before it stay uncounted.

    Result keys: compression_candidates (runs found), compression_filled (updated, or would be: candidates
    with anything to fill), compression_tokens_saved / compression_usd_saved (their sum)."""
    only = [str(r) for r in run_ids] if run_ids is not None else None
    ids = [str(r[0]) for r in conn.execute(_FILL_CANDIDATES_SQL, {"idle": int(idle_s), "only": only})]
    stats = {"compression_candidates": len(ids), "compression_filled": 0, "compression_tokens_saved": 0,
             "compression_usd_saved": 0.0, "compression_approx_requests": 0}
    for i in range(0, len(ids), _RUN_CHUNK):
        chunk = ids[i:i + _RUN_CHUNK]
        comp = _compression(conn, chunk)
        rows = [{"run_id": rid, **_comp_cols(comp.get(rid))} for rid in chunk]
        rows = [r for r in rows if r["compression_tokens_saved"] or r["compression_tokens_added"]
                or r["compression_usd_saved"]]
        if apply:
            conn.execute(_LOCK_TIMEOUT)
        for r in rows:
            if apply and not conn.execute(_FILL_UPDATE_SQL, r).rowcount:
                continue
            stats["compression_filled"] += 1
            stats["compression_tokens_saved"] += r["compression_tokens_saved"]
            stats["compression_usd_saved"] += r["compression_usd_saved"]
            stats["compression_approx_requests"] += r["compression_approx_requests"]
        if apply:
            conn.commit()
    if not apply:
        conn.rollback()
    stats["compression_usd_saved"] = round(stats["compression_usd_saved"], 6)
    return stats


# --- Link backfilled runs to Claude Code sessions -------------------------------------------------------
#: A proxy usage row matches a transcript assistant message with the same (cache read, cache write, output)
#: tokens recorded within this many seconds.
LINK_WINDOW_S = 180
#: Weak fingerprints: a message (or usage row) with cache read + cache write below this is never matched, so
#: zero or near-zero usage (errors, aborted or synthetic entries) cannot link a run.
LINK_MIN_CACHE_TOKENS = 1024
#: Transcript lines longer than this (characters) are skipped unparsed.
LINK_MAX_LINE = 8 * 1024 * 1024
_LINK_UPDATES = (
    "UPDATE cc_runs SET session_id = %(session)s WHERE run_id = %(run)s::uuid AND session_id = ''",
    """UPDATE cc_runs SET parent_run_id = %(parent)s::uuid WHERE run_id = %(run)s::uuid AND parent_run_id IS NULL
       AND %(parent)s::uuid IS NOT NULL AND run_id <> %(parent)s::uuid""",
    """UPDATE cc_runs SET tool_use_id = %(tool)s WHERE run_id = %(run)s::uuid AND tool_use_id = ''
       AND %(tool)s <> '' AND parent_run_id = %(root)s::uuid""",
)


def _default_projects_root():
    from pathlib import Path
    return Path.home() / ".claude" / "projects"


def _transcript_files(root, min_mtime: float) -> list:
    """(path, session, agent, toolUseId) of main and subagent transcripts modified at or after min_mtime."""
    from pathlib import Path
    out = []
    try:
        projects = [p for p in Path(root).iterdir() if p.is_dir()]
    except OSError:
        return out
    for proj in projects:
        try:
            found = [(p, p.stem, "main") for p in proj.glob("*.jsonl")]
            found += [(p, p.parent.parent.name, p.stem[len("agent-"):])
                      for p in proj.glob("*/subagents/agent-*.jsonl")]
        except OSError:
            continue
        for path, session, agent in found:
            try:
                if path.stat().st_mtime < min_mtime:
                    continue
            except OSError:
                continue
            tool = ""
            if agent != "main":
                try:
                    meta = json.loads(path.with_name(path.stem + ".meta.json").read_text(encoding="utf-8-sig"))
                    if isinstance(meta, dict) and isinstance(meta.get("toolUseId"), str):
                        tool = meta["toolUseId"]
                except (OSError, ValueError):
                    pass
            out.append((path, session, agent, tool))
    return out


def _index_transcripts(files: list) -> dict:
    """(cache read, cache write, output) -> [(timestamp, session, agent)] over the assistant messages."""
    from datetime import datetime
    idx: dict = defaultdict(list)
    for path, session, agent, _ in files:
        try:
            f = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with f:
            for line in f:
                if len(line) > LINK_MAX_LINE or '"assistant"' not in line or '"usage"' not in line:
                    continue
                try:
                    d = json.loads(line)
                    u = (d.get("message") or {}).get("usage")
                    if d.get("type") != "assistant" or not isinstance(u, dict):
                        continue
                    ts = datetime.fromisoformat(str(d["timestamp"]).replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        continue
                    key = (int(u.get("cache_read_input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0),
                           int(u.get("output_tokens") or 0))
                except (ValueError, TypeError, KeyError, AttributeError):
                    continue
                if key[0] + key[1] < LINK_MIN_CACHE_TOKENS:
                    continue
                idx[key].append((ts, session, agent))
    return idx


def link_sessions(conn: Any, projects_root=None, apply: bool = False, run_ids: Optional[Iterable[str]] = None,
                  window_s: int = LINK_WINDOW_S, batch: int = _RUN_CHUNK) -> dict:
    """Link runs with an empty session_id (backfilled from proxy data) to Claude Code transcripts.

    Each usage row of such a run is matched to transcript assistant messages by (cache read, cache write,
    output) tokens within `window_s` seconds (rows and messages with cache read + cache write below
    LINK_MIN_CACHE_TOKENS are never matched); it matches uniquely when all candidates are one (session,
    agent). A run is linked when >= 1 row matches uniquely and every matched row agrees on that (session,
    agent) (an ambiguous row must include it); otherwise it is ``conflicting`` (rows disagree) or
    ``unmatched``. Transcripts last modified before the oldest candidate usage row - 1 day are not read.

    Per session: the root is an existing top-level run already carrying that session_id, else the run matched
    to agent 'main' whose first matched request is earliest, else the earliest linked run. Every other linked
    run becomes a child of the root: subagent runs with tool_use_id = the subagent meta's toolUseId
    (``children_subagent``), runs of the main agent (side calls, other conversation keys) with tool_use_id
    left empty (``children_session``; decision 2: in-session requests belong to the session). Only empty values
    are filled (session_id = '', parent_run_id IS NULL, tool_use_id = ''); run ids, totals and fact rows are
    never changed (the run list sums children into the family totals, so nothing is double counted). A run
    with children of its own stays top-level (``kept_top_level``) so no grandchildren appear. tool_use_id is
    filled only on a run whose parent is (or becomes) the session root. Each batch is its
    own transaction with SET LOCAL lock_timeout. apply=False (the default) only counts. Once linked a run has
    a session_id, so re-running is a no-op.

    The counts are what the pass planned (dry run: would do); the UPDATEs still re-check that each value is
    empty, so a value set concurrently is kept and the count may then be higher than what was written.

    Result keys: runs (candidates), usage_rows, rows_matched (uniquely), rows_ambiguous, transcripts (read),
    runs_linked, roots (new roots), children_subagent, children_session, kept_top_level, unmatched,
    conflicting, applied."""
    from datetime import timedelta
    only = [str(r) for r in run_ids] if run_ids is not None else None
    cands = [str(r[0]) for r in conn.execute(
        """SELECT run_id FROM cc_runs WHERE session_id = ''
           AND (%(only)s::uuid[] IS NULL OR run_id = ANY(%(only)s::uuid[]))""", {"only": only})]
    stats = {"applied": bool(apply), "runs": len(cands), "usage_rows": 0, "rows_matched": 0, "rows_ambiguous": 0,
             "transcripts": 0, "runs_linked": 0, "roots": 0, "children_subagent": 0, "children_session": 0,
             "kept_top_level": 0, "unmatched": 0, "conflicting": 0}
    rows = conn.execute(
        """SELECT run_id, created_at, cache_read_tokens, cache_write_tokens, output_tokens FROM cc_llm_usage
           WHERE run_id = ANY(%(ids)s::uuid[]) ORDER BY created_at""", {"ids": cands}).fetchall() if cands else []
    conn.rollback()  # no transaction stays open while transcripts are read
    stats["usage_rows"] = len(rows)
    files = []
    if rows:
        oldest = min(r[1] for r in rows) - timedelta(days=1)
        files = _transcript_files(projects_root or _default_projects_root(), oldest.timestamp())
    stats["transcripts"] = len(files)
    tools = {(s, a): t for _, s, a, t in files if a != "main"}
    idx = _index_transcripts(files)
    pairs: dict = defaultdict(set)  # run -> {(session, agent)} of its uniquely matched rows
    first: dict = {}  # run -> its earliest uniquely matched usage row
    ambiguous: dict = defaultdict(list)  # run -> candidate sets of its ambiguous rows
    for rid, ts, cr, cw, out in rows:
        rid = str(rid)
        if int(cr or 0) + int(cw or 0) < LINK_MIN_CACHE_TOKENS:
            continue
        hits = {(s, a) for t, s, a in idx.get((int(cr or 0), int(cw or 0), int(out or 0)), ())
                if abs((t - ts).total_seconds()) < window_s}
        if len(hits) == 1:
            stats["rows_matched"] += 1
            pairs[rid] |= hits
            first.setdefault(rid, ts)
        elif hits:
            stats["rows_ambiguous"] += 1
            ambiguous[rid].append(hits)
    linked: dict = {}  # run -> (session, agent)
    for rid in cands:
        got = pairs.get(rid)
        if not got:
            stats["unmatched"] += 1
        elif len(got) > 1 or any(not (got & h) for h in ambiguous.get(rid, ())):
            stats["conflicting"] += 1
        else:
            linked[rid] = next(iter(got))
    stats["runs_linked"] = len(linked)
    if not linked:
        conn.rollback()
        return stats
    ids = list(linked)
    info = {str(r[0]): (r[1], bool(r[2])) for r in conn.execute(
        """SELECT r.run_id, r.parent_run_id::text,
                  EXISTS (SELECT 1 FROM cc_runs k WHERE k.parent_run_id = r.run_id)
           FROM cc_runs r WHERE r.run_id = ANY(%(ids)s::uuid[])""", {"ids": ids})}
    by_session: dict = defaultdict(list)
    for rid, (s, _) in linked.items():
        by_session[s].append(rid)
    existing = {r[0]: str(r[1]) for r in conn.execute(
        """SELECT DISTINCT ON (session_id) session_id, run_id FROM cc_runs
           WHERE session_id = ANY(%(s)s::text[]) AND parent_run_id IS NULL ORDER BY session_id, started_at""",
        {"s": sorted(by_session)})}
    updates = []
    for s, members in by_session.items():
        order = sorted(members, key=lambda r: (first[r], r))
        root = existing.get(s)
        top = [r for r in order if not info[r][0]]
        if root is None and top:
            root = ([r for r in top if linked[r][1] == "main"] or top)[0]
            stats["roots"] += 1
        for rid in order:
            agent = linked[rid][1]
            parent, tool = None, ""
            if rid != root and root is not None and not info[rid][0]:
                if info[rid][1]:
                    stats["kept_top_level"] += 1
                else:
                    parent = root
                    stats["children_session" if agent == "main" else "children_subagent"] += 1
            if agent != "main" and root is not None and root in (parent, info[rid][0]):
                tool = tools.get((s, agent), "")  # only under the session root
            updates.append({"run": rid, "session": s[:64], "parent": parent, "tool": tool[:64], "root": root})
    conn.rollback()  # end the read transaction; each batch below is its own
    if not apply:
        return stats
    from context_compiler import catalog_store, privacy_stage
    for u in updates:  # the session id as the run's workspace stores it (Standard unchanged; pseudonym or "")
        u["session"] = privacy_stage.session(conn, catalog_store.workspace_of_run(conn, u["run"]), u["session"])
    conn.rollback()
    for i in range(0, len(updates), batch):
        conn.execute(_LOCK_TIMEOUT)
        with conn.cursor() as cur:
            for sql in _LINK_UPDATES:
                cur.executemany(sql, updates[i:i + batch])
        conn.commit()
    return stats


# --- Name subagent runs after their Task call -----------------------------------------------------------
_NAME_CANDIDATES_SQL = """SELECT r.run_id::text, r.tool_use_id, COALESCE(NULLIF(r.session_id, ''), p.session_id, ''),
       r.started_at
FROM cc_runs r LEFT JOIN cc_runs p ON p.run_id = r.parent_run_id
WHERE r.tool_use_id <> '' AND r.agent_name = ''
  AND (%(only)s::uuid[] IS NULL OR r.run_id = ANY(%(only)s::uuid[]))
ORDER BY r.run_id"""
_NAME_UPDATE_SQL = """UPDATE cc_runs SET agent_name = %(name)s,
    agent_type = CASE WHEN agent_type = '' THEN %(type)s ELSE agent_type END
WHERE run_id = %(run)s::uuid AND agent_name = ''"""


def _session_transcripts(root, sessions: set) -> list:
    """Main and subagent transcripts of the given sessions (canonical uuids only), under every project."""
    from pathlib import Path
    from context_compiler.runs import canonical_uuid
    out = []
    try:
        projects = [p for p in Path(root).iterdir() if p.is_dir()]
    except OSError:
        return out
    for s in sorted(x for x in sessions if canonical_uuid(x) == x):
        for proj in projects:
            try:
                main = proj / f"{s}.jsonl"
                if main.is_file():
                    out.append(main)
                out += sorted((proj / s / "subagents").glob("agent-*.jsonl"))
            except OSError:
                continue
    return out


def _spawn_labels(files: list, wanted: set) -> dict:
    """tool_use_id -> (description, subagent_type) of the Task/Agent tool_use blocks with those ids in the
    transcripts' assistant messages (lines over LINK_MAX_LINE are skipped unparsed)."""
    from context_compiler.runs import SUBAGENT_TOOLS, agent_label
    found: dict = {}
    for path in files:
        if len(found) >= len(wanted):
            break
        try:
            f = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with f:
            for line in f:
                if len(line) > LINK_MAX_LINE or '"tool_use"' not in line or not (
                        '"Task"' in line or '"Agent"' in line):
                    continue
                try:
                    d = json.loads(line)
                    content = (d.get("message") or {}).get("content") if d.get("type") == "assistant" else None
                except (ValueError, AttributeError):
                    continue
                for b in content if isinstance(content, list) else ():
                    if (isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") in SUBAGENT_TOOLS
                            and b.get("id") in wanted and b["id"] not in found):
                        label = agent_label(b.get("input"))
                        if label[0] or label[1]:
                            found[b["id"]] = label
    return found


def fill_agent_names(conn: Any, projects_root=None, apply: bool = False, run_ids: Optional[Iterable[str]] = None,
                     batch: int = _RUN_CHUNK) -> dict:
    """Fill cc_runs.agent_name / agent_type of subagent runs (tool_use_id set, agent_name still '') from the
    spawning Task/Agent call's input.description / subagent_type in Claude Code transcripts (default
    ~/.claude/projects). Runs with a session (their own, else their parent's) read only that session's main
    and subagent transcripts; runs without one read every transcript modified since 1 day before the oldest
    such run started. Only empty values are filled (the UPDATE re-checks agent_name = ''), so re-running is a
    no-op. apply=False (the default) only counts. Each batch is its own transaction with SET LOCAL lock_timeout.
    A Task call with a subagent_type but no description is not used (the name is what the pass fills; the run
    stays a candidate).

    Result keys: applied, candidates, transcripts (read), names_found, names_filled (written, or would be)."""
    only = [str(r) for r in run_ids] if run_ids is not None else None
    cands = conn.execute(_NAME_CANDIDATES_SQL, {"only": only}).fetchall()
    conn.rollback()  # no transaction stays open while transcripts are read
    stats = {"applied": bool(apply), "candidates": len(cands), "transcripts": 0, "names_found": 0,
             "names_filled": 0}
    if not cands:
        return stats
    root = projects_root or _default_projects_root()
    files = _session_transcripts(root, {str(s) for _, _, s, _ in cands if s})
    no_session = [st for _, _, s, st in cands if not s and st is not None]
    if no_session:
        from datetime import timedelta
        seen = set(files)
        files += [p for p, _, _, _ in _transcript_files(root, (min(no_session) - timedelta(days=1)).timestamp())
                  if p not in seen]
    stats["transcripts"] = len(files)
    labels = _spawn_labels(files, {str(t) for _, t, _, _ in cands})
    updates = [{"run": rid, "name": labels[t][0], "type": labels[t][1]} for rid, t, _, _ in cands if t in labels]
    updates = [u for u in updates if u["name"]]
    stats["names_found"] = len(updates)
    if not apply:
        stats["names_filled"] = len(updates)
        return stats
    for i in range(0, len(updates), batch):
        conn.execute(_LOCK_TIMEOUT)
        for u in updates[i:i + batch]:
            stats["names_filled"] += conn.execute(_NAME_UPDATE_SQL, u).rowcount or 0
        conn.commit()
    return stats


# --- Re-title runs and fill their origin --------------------------------------------------------------
#: Rows whose stored title may be a wrapper or empty, or whose origin is still undecided. Subagent runs only
#: need their origin. The Rust rule (runs.repair_title) makes the final call per row.
_TITLE_CANDIDATES_SQL = """SELECT r.run_id, r.client, r.title, r.origin, r.parent_run_id IS NOT NULL,
       EXTRACT(EPOCH FROM r.started_at)::bigint
FROM cc_runs r
WHERE r.ended_at < NOW() - make_interval(secs => %(idle)s)
  AND (%(only)s::uuid[] IS NULL OR r.run_id = ANY(%(only)s::uuid[]))
  AND (r.origin = 'unknown'
       OR (r.parent_run_id IS NULL AND (r.title = '' OR r.title LIKE '%%<%%'
           OR r.title LIKE 'This session is being continued%%' OR r.title LIKE 'Another Claude session sent%%')))
ORDER BY r.run_id"""
_TITLE_UPDATE_SQL = "UPDATE cc_runs SET title = %(new)s WHERE run_id = %(run)s::uuid AND title = %(old)s"
_ORIGIN_UPDATE_SQL = """UPDATE cc_runs SET origin = %(origin)s, origin_sender = %(sender)s
WHERE run_id = %(run)s::uuid AND origin = 'unknown'"""


def plan_title_fixes(rows: Iterable[tuple]) -> tuple:
    """(title fixes, origin fixes) for candidate rows (run_id, client, title, origin, is_subagent, started epoch).
    Pure: every decision is the Rust rule. A good title is never touched; the origin only changes from 'unknown'
    and is read from the stored title's kind (labels only), so a row that already has a real origin is left alone.
    A second run finds nothing to change (the new title is good and the origin is no longer unknown)."""
    from context_compiler.runs import classify_prompt, repair_title, run_origin
    titles, origins = [], []
    for rid, client, title, origin, is_sub, started in rows:
        rid, title, client = str(rid), title or "", client or ""
        generated = title == "Continued session" or (" · " in title and title.endswith(" UTC"))  # repair_title wrote it
        if origin == "unknown" and not generated:
            kind, sender = classify_prompt({"role": "user", "content": title}) if title else ("unknown", "")
            if not is_sub and kind == "unknown" and title and not repair_title(title, client, 0):
                kind = "human"  # a real stored title is the first typed prompt (older rows keep nothing else)
            o, who = run_origin(kind, sender, bool(is_sub), client)
            if o != "unknown":
                origins.append({"run": rid, "origin": o, "sender": who[:64]})
        if not is_sub:
            new = repair_title(title, client, int(started or 0))
            if new is not None and new != title:
                titles.append({"run": rid, "old": title, "new": new[:200]})
    return titles, origins


def fix_titles(conn: Any, run_ids: Optional[Iterable[str]] = None, apply: bool = False,
               idle_s: int = ORPHAN_IDLE_S) -> dict:
    """Re-title root runs whose title is empty or starts with wrapper text ("Continued session", "Message from
    <sender>: ...", or "<client> session · <date>") and fill `origin` where it is still 'unknown'. Only runs idle
    for `idle_s` seconds are touched (a live run is titled by the proxy on its next turn). The UPDATEs re-check
    the old value, so a row changed meanwhile is skipped and a second run is a no-op. apply=False only counts.

    Result keys: title_candidates, titles_fixed (written, or would be), origins_filled."""
    only = [str(r) for r in run_ids] if run_ids is not None else None
    rows = conn.execute(_TITLE_CANDIDATES_SQL, {"idle": int(idle_s), "only": only}).fetchall()
    conn.rollback()
    titles, origins = plan_title_fixes(rows)
    stats = {"applied": bool(apply), "title_candidates": len(rows), "titles_fixed": 0, "origins_filled": 0}
    if not apply:
        stats["titles_fixed"], stats["origins_filled"] = len(titles), len(origins)
        return stats
    for sql, items, key in ((_TITLE_UPDATE_SQL, titles, "titles_fixed"), (_ORIGIN_UPDATE_SQL, origins, "origins_filled")):
        for i in range(0, len(items), _RUN_CHUNK):
            conn.execute(_LOCK_TIMEOUT)
            for it in items[i:i + _RUN_CHUNK]:
                stats[key] += conn.execute(sql, it).rowcount or 0
            conn.commit()
    return stats
