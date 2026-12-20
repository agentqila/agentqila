"""Task readiness read models for the dashboard (plan B10, slice R5): the Runs chip per run, the per-version list on
a run's Quality tab, and the evaluator spend line (kept apart from agent spend). Chips are decided in Rust
(`_core.readiness_chips`, crates/cc-rules/src/readiness.rs). A database without cc_readiness (schema not applied
yet) gives empty views; each read runs in a savepoint so a missing table never breaks the caller's transaction."""
from __future__ import annotations

import json
from typing import Optional

CHIPS = ("ready", "clarify", "late", "unavailable")
#: never shown as the run's current readiness
NOT_CURRENT = ("obsolete", "cancelled", "pending")


def _rows(conn, sql: str, params) -> Optional[list]:
    import psycopg
    try:
        tx = getattr(conn, "transaction", None)
        if tx is None:
            return conn.execute(sql, params).fetchall()
        with tx():
            return conn.execute(sql, params).fetchall()
    except psycopg.errors.UndefinedTable:
        return None


def _chips(pairs: list) -> list:
    from context_compiler._core import readiness_chips
    return json.loads(readiness_chips(json.dumps(pairs))) if pairs else []


def _f(v):
    return None if v is None else round(float(v), 6)


def run_chips(conn, run_ids: list) -> dict:
    """{span_id: {chip, verdict, status, version_seq, mode, cost_usd, latency_ms, wait_ms}}: each run's latest row
    that can be current (obsolete, cancelled and pending rows are skipped); runs whose chip is None are left out."""
    if not run_ids:
        return {}
    rows = _rows(conn, """
        SELECT DISTINCT ON (span_id) span_id, status, verdict, version_seq, mode, cost_usd, latency_ms, wait_ms
        FROM cc_readiness WHERE span_id = ANY(%(ids)s::uuid[]) AND status <> ALL(%(skip)s)
        ORDER BY span_id, created_at DESC""", {"ids": [str(i) for i in run_ids], "skip": list(NOT_CURRENT)})
    if not rows:
        return {}
    chips = _chips([[r[1], r[2]] for r in rows])
    return {str(r[0]): {"chip": ch, "verdict": r[2], "status": r[1], "version_seq": r[3], "mode": r[4],
                        "cost_usd": _f(r[5]), "latency_ms": _f(r[6]), "wait_ms": _f(r[7])}
            for r, ch in zip(rows, chips) if ch is not None}


def _questions(stored, protection, can_view_content: bool):
    """(questions shown, state). Text only for a reader with the content permission and questions stored in the
    clear (Standard). Sealed: a `sealed` state, never the marker as if it were a question. Encrypted, or recorded
    before the protection was tracked: withheld (the dashboard never sends ciphertext)."""
    if not can_view_content:
        return [], "withheld"
    if protection == "standard":
        return [q for q in (stored or []) if isinstance(q, str)], "shown"
    if protection == "sealed":
        return [], "sealed"
    if protection == "encrypted":
        return [], "encrypted"
    return [], "withheld"


def run_rows(conn, run_ids: list, limit: int = 200, can_view_content: bool = False) -> list:
    """Every assessment of the runs, newest first: one entry per instruction version and attempt. Questions are
    gated (`_questions`); readers without the content permission get the count and the reason codes only."""
    if not run_ids:
        return []
    rows = _rows(conn, """
        SELECT created_at, turn_seq, version_seq, mode, trigger, status, verdict, reason_codes, questions,
               questions_protection, cost_usd, input_tokens, output_tokens, latency_ms, wait_ms,
               agent_acted_before_result
        FROM cc_readiness WHERE run_id = ANY(%(ids)s::uuid[]) OR span_id = ANY(%(ids)s::uuid[])
        ORDER BY created_at DESC LIMIT %(n)s""", {"ids": [str(i) for i in run_ids], "n": limit})
    if not rows:
        return []
    chips = _chips([[r[5], r[6]] for r in rows])
    out = []
    for r, ch in zip(rows, chips):
        qs, state = _questions(r[8], r[9], can_view_content)
        out.append({"time": r[0].isoformat() if r[0] else None, "turn_seq": r[1], "version_seq": r[2], "mode": r[3],
                    "trigger": r[4], "status": r[5], "verdict": r[6], "reason_codes": list(r[7] or []),
                    "questions": qs, "questions_state": state, "question_count": len(r[8] or []),
                    "cost_usd": _f(r[10]), "input_tokens": r[11], "output_tokens": r[12], "latency_ms": _f(r[13]),
                    "wait_ms": _f(r[14]), "agent_acted": r[15], "chip": ch})
    return out


def summary(conn, hours: int, run_set_sql: str = "TRUE", params: Optional[dict] = None) -> dict:
    """Chip counts over the window (each row as recorded; rows that are never current are not counted) and the
    evaluator's own spend: calls that reached an evaluator, their tokens and cost. Never mixed into agent spend."""
    p = {"h": int(hours), **(params or {})}
    rows = _rows(conn, f"""
        SELECT status, verdict, COUNT(*), COALESCE(SUM(cost_usd), 0), COALESCE(SUM(input_tokens), 0),
               COALESCE(SUM(output_tokens), 0),
               COUNT(*) FILTER (WHERE status IN ('done', 'late') AND evaluator_destination IS NOT NULL
                                AND verdict IS DISTINCT FROM 'unavailable')
        FROM cc_readiness WHERE created_at >= NOW() - make_interval(hours => %(h)s) AND {run_set_sql}
        GROUP BY status, verdict""", p) or []
    counts = {c: 0 for c in CHIPS}
    ev = {"calls": 0, "cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0}
    for (status, verdict, n, cost, tin, tout, calls), ch in zip(rows, _chips([[r[0], r[1]] for r in rows])):
        if ch is not None:
            counts[ch] += int(n)
        ev["calls"] += int(calls)
        ev["cost_usd"] += float(cost)
        ev["input_tokens"] += int(tin)
        ev["output_tokens"] += int(tout)
    ev["cost_usd"] = round(ev["cost_usd"], 6)
    # counts are assessments (one per instruction version and attempt), not runs
    return {"hours": int(hours), "unit": "assessments", "counts": counts, "evaluator": ev}
