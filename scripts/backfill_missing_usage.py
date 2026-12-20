#!/usr/bin/env python3
"""Rebuild cc_llm_usage rows that a failed insert left missing (re-runnable, insert only).

A request whose `usage_record` trace step is `applied` recorded real token usage, but if the proxy's cc_llm_usage
insert failed (database down, restart window) there is no usage row: its spend is missing from every cost figure.
The trace step still holds the token counts (input, cache read, cache write 5m/1h, output), so the row can be rebuilt:

    created_at   the usage_record step's time
    request_id, run_id, turn_seq, span_id, agent_id   the step's own columns
    model        the same request's `provider_policy` step (detail.model), else the run's model (cc_runs.model)
    tokens       detail of the usage_record step
    estimated    detail.estimated (a streamed call the proxy had to estimate)

NOT stored on the trace, so left at their defaults: latency_ms (NULL), request_bytes_original / request_bytes_sent (0).
A request with no model anywhere is inserted with model '' (unpriced) and counted as `no_model`.

    python scripts/backfill_missing_usage.py [--since ISO] [--until ISO]            # DRY RUN: counts and dollars only
    python scripts/backfill_missing_usage.py --since ISO --until ISO --apply        # write

The dry run runs inside BEGIN READ ONLY (and the connection is opened read-only), so it can be pointed at the live
database; --apply is the only path that writes and refuses to run without --since. Output: counts and estimated
dollars only, never content. The DSN comes from CC_METRICS_DSN (or --dsn-env NAME, or cc.config.json metrics_dsn)
and is never printed. cc_runs counters are not touched (the proxy already incremented them for these requests).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "python"))

#: usage_record steps (applied) with no cc_llm_usage row of the same request.
FIND_SQL = """
SELECT s.created_at, s.request_id, s.run_id, s.turn_seq, s.span_id, COALESCE(s.agent_id, ''),
       COALESCE((s.detail->>'input_tokens')::bigint, 0), COALESCE((s.detail->>'cache_read_tokens')::bigint, 0),
       COALESCE((s.detail->>'cache_write_tokens')::bigint, 0), COALESCE((s.detail->>'cache_write_1h_tokens')::bigint, 0),
       COALESCE((s.detail->>'output_tokens')::bigint, 0), COALESCE((s.detail->>'estimated')::boolean, FALSE),
       COALESCE((SELECT p.detail->>'model' FROM cc_trace_steps p
                 WHERE p.request_id = s.request_id AND p.component = 'provider_policy' AND p.detail ? 'model'
                 ORDER BY p.seq LIMIT 1),
                (SELECT r.model FROM cc_runs r WHERE r.run_id = s.run_id), '') AS model
FROM cc_trace_steps s
WHERE s.component = 'usage_record' AND s.action = 'applied' AND s.detail ? 'input_tokens'
  AND s.created_at >= %(since)s AND s.created_at < %(until)s
  AND NOT EXISTS (SELECT 1 FROM cc_llm_usage u WHERE u.request_id = s.request_id)
ORDER BY s.created_at
"""

INSERT_SQL = """INSERT INTO cc_llm_usage (created_at, agent_id, span_id, model, input_tokens, cache_read_tokens,
    cache_write_tokens, cache_write_1h_tokens, output_tokens, request_bytes_original, request_bytes_sent,
    request_id, run_id, turn_seq, estimated)
SELECT %(created_at)s, %(agent_id)s, %(span_id)s, %(model)s, %(input_tokens)s, %(cache_read_tokens)s,
       %(cache_write_tokens)s, %(cache_write_1h_tokens)s, %(output_tokens)s, 0, 0, %(request_id)s, %(run_id)s,
       %(turn_seq)s, %(estimated)s
WHERE NOT EXISTS (SELECT 1 FROM cc_llm_usage u WHERE u.request_id = %(request_id)s)"""

KEYS = ("created_at", "request_id", "run_id", "turn_seq", "span_id", "agent_id", "input_tokens", "cache_read_tokens",
        "cache_write_tokens", "cache_write_1h_tokens", "output_tokens", "estimated", "model")


def _dsn(env_name: str) -> str:
    v = os.environ.get(env_name, "")
    if v:
        return v
    try:
        return json.loads((ROOT / "cc.config.json").read_text(encoding="utf-8")).get("metrics_dsn") or ""
    except Exception:
        return ""


def _ts(text: str):
    dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def find_missing(conn, since, until) -> list:
    return [dict(zip(KEYS, r)) for r in conn.execute(FIND_SQL, {"since": since, "until": until}).fetchall()]


def estimate(rows: list) -> dict:
    """Counts and the estimated dollars of the missing rows (priced like every usage row: llm_usage.cost_of)."""
    from context_compiler.llm_usage import cost_of
    total, by_model, no_model, estimated = 0.0, {}, 0, 0
    for r in rows:
        if not r["model"]:
            no_model += 1
            continue
        c = cost_of(r["model"], int(r["input_tokens"]), int(r["output_tokens"]), int(r["cache_read_tokens"]),
                    int(r["cache_write_tokens"]), int(r["cache_write_1h_tokens"]))["cost"]
        total += c
        by_model[r["model"]] = by_model.get(r["model"], 0) + 1
        estimated += 1 if r["estimated"] else 0
    first = min((r["created_at"] for r in rows), default=None)
    last = max((r["created_at"] for r in rows), default=None)
    return {"missing_rows": len(rows), "estimated_usd": round(total, 4), "no_model": no_model,
            "proxy_estimated_rows": estimated, "by_model": by_model,
            "first": first.isoformat() if first else None, "last": last.isoformat() if last else None}


def run(dsn: str, since, until, apply: bool) -> dict:
    import psycopg
    if apply:
        with psycopg.connect(dsn) as conn:
            rows = find_missing(conn, since, until)
            written = 0
            for r in rows:
                cur = conn.execute(INSERT_SQL, r)
                written += cur.rowcount
            conn.commit()
        out = estimate(rows)
        out.update(mode="apply", written=written)
        return out
    # dry run: a read-only connection and a read-only transaction; nothing here can write
    with psycopg.connect(dsn, options="-c default_transaction_read_only=on") as conn:
        conn.execute("SET LOCAL statement_timeout = 60000")
        rows = find_missing(conn, since, until)
        conn.rollback()
    out = estimate(rows)
    out.update(mode="dry-run", written=0)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--since", default=None, help="ISO time, UTC if no zone (default: the oldest step; required with --apply)")
    ap.add_argument("--until", default=None, help="ISO time, exclusive (default: now)")
    ap.add_argument("--apply", action="store_true", help="write the rebuilt rows (default: dry run, counts only)")
    ap.add_argument("--dsn-env", default="CC_METRICS_DSN", help="environment variable holding the DSN")
    a = ap.parse_args(argv)
    if a.apply and not a.since:
        print("--apply needs --since (and should have --until): name the window you checked in the dry run")
        return 2
    dsn = _dsn(a.dsn_env)
    if not dsn:
        print("no DSN: set CC_METRICS_DSN (or --dsn-env NAME, or metrics_dsn in cc.config.json)")
        return 2
    since = _ts(a.since) if a.since else datetime(2000, 1, 1, tzinfo=timezone.utc)
    until = _ts(a.until) if a.until else datetime.now(timezone.utc)
    print(json.dumps(run(dsn, since, until, a.apply), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
