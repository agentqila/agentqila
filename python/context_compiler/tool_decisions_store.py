"""cc_tool_decisions (spec Phase B): one row per tool decision. DDL, insert and the reads (Advisor, API).

Kept identical to the block appended to metrics/schema.sql (a test checks it). prev_request_id (beyond the spec's
column list) is the request whose response proposed the call: the Advisor prices a refused proposal from its
cc_llm_usage row through idx_llm_usage_request.
"""
from __future__ import annotations

import time
from typing import Any

TOOL_DECISIONS_DDL = """
-- Tool decisions (governed telemetry, phase B): one row per tool call the client sent a result for.
CREATE TABLE IF NOT EXISTS cc_tool_decisions (
    id              BIGSERIAL PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    request_id      UUID NOT NULL,
    run_id          UUID,
    conversation_id VARCHAR(64) NOT NULL DEFAULT '',
    agent_id        VARCHAR(255) NOT NULL DEFAULT '',
    client          VARCHAR(32) NOT NULL DEFAULT '',
    client_version  VARCHAR(32) NOT NULL DEFAULT '',
    tool_use_id     VARCHAR(64) NOT NULL DEFAULT '',
    tool            VARCHAR(128) NOT NULL DEFAULT '',
    command_class   VARCHAR(32) NOT NULL DEFAULT '',
    outcome         VARCHAR(16) NOT NULL,
    interrupted     BOOLEAN NOT NULL DEFAULT FALSE,
    gap_ms          INTEGER,
    prev_request_id UUID
);
CREATE INDEX IF NOT EXISTS idx_tool_decisions_created ON cc_tool_decisions(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tool_decisions_run ON cc_tool_decisions(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_tool_decisions_request ON cc_tool_decisions(request_id);
"""

INSERT_SQL = """INSERT INTO cc_tool_decisions (created_at, request_id, run_id, conversation_id, agent_id, client,
    client_version, tool_use_id, tool, command_class, outcome, interrupted, gap_ms, prev_request_id)
VALUES (to_timestamp(%(created_at)s), %(request_id)s::uuid, %(run_id)s::uuid, %(conversation_id)s, %(agent_id)s,
    %(client)s, %(client_version)s, %(tool_use_id)s, %(tool)s, %(command_class)s, %(outcome)s, %(interrupted)s,
    %(gap_ms)s, %(prev_request_id)s::uuid)"""


def insert_params(r: Any) -> dict:
    def s(k: str, n: int) -> str:
        return str(r.get(k) or "")[:n]

    gap = r.get("gap_ms")
    return {"created_at": float(r.get("created_at") or time.time()), "request_id": str(r["request_id"]),
            "run_id": r.get("run_id") or None, "conversation_id": s("conversation_id", 64),
            "agent_id": s("agent_id", 255), "client": s("client", 32), "client_version": s("client_version", 32),
            "tool_use_id": s("tool_use_id", 64), "tool": s("tool", 128), "command_class": s("command_class", 32),
            "outcome": s("outcome", 16), "interrupted": bool(r.get("interrupted")),
            "gap_ms": int(gap) if gap is not None else None, "prev_request_id": r.get("prev_request_id") or None}


DECISION_ROWS = 20000
LIST_LIMIT = 500
SUMMARY_TOOLS = 200
REFUSED = ("rejected_user", "denied_rule", "denied_hook")

FETCH_SQL = """SELECT d.created_at, d.request_id, d.run_id, d.client, d.tool, d.command_class, d.outcome, d.interrupted,
       d.gap_ms, u.model, u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens,
       u.cache_write_1h_tokens
FROM cc_tool_decisions d
LEFT JOIN LATERAL (SELECT model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cache_write_1h_tokens
                   FROM cc_llm_usage
                   WHERE d.outcome IN ('rejected_user', 'denied_rule', 'denied_hook')
                     AND request_id = d.prev_request_id
                   LIMIT 1) u ON TRUE
WHERE (%(since)s::timestamptz IS NULL OR d.created_at >= %(since)s::timestamptz)
  AND (%(ids)s::uuid[] IS NULL OR d.run_id = ANY(%(ids)s::uuid[]))
ORDER BY d.created_at DESC LIMIT %(limit)s"""
#: `{SET}` is empty, or (a view level, `set_clause`) keeps the rows of the runs inside a department's or the org's run set.
_FILTER = """created_at >= %(since)s AND (%(client)s::text IS NULL OR client = %(client)s::text)
  AND (%(run)s::uuid IS NULL OR run_id = %(run)s::uuid)
  AND (%(runs)s::uuid[] IS NULL OR run_id = ANY(%(runs)s::uuid[])){SET}"""
TOTALS_SQL = f"SELECT outcome, COUNT(*) FROM cc_tool_decisions WHERE {_FILTER} GROUP BY outcome"
BY_TOOL_SQL = (f"SELECT outcome, tool, COUNT(*) FROM cc_tool_decisions WHERE {_FILTER} "
               "GROUP BY outcome, tool ORDER BY COUNT(*) DESC LIMIT %(limit)s")
FIRST_SQL = "SELECT MIN(created_at) FROM cc_tool_decisions"
GAP_SQL = f"""SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY g), percentile_cont(0.95) WITHIN GROUP (ORDER BY g),
       COUNT(*)
FROM (SELECT MAX(gap_ms) AS g FROM cc_tool_decisions WHERE {_FILTER} AND gap_ms IS NOT NULL
      GROUP BY request_id HAVING bool_and(outcome = 'approved')) s"""
LIST_SQL = """SELECT created_at, request_id, run_id, conversation_id, client, client_version, tool_use_id, tool,
       command_class, outcome, interrupted, gap_ms
FROM cc_tool_decisions
WHERE (%(run)s::uuid IS NULL OR run_id = %(run)s::uuid) AND (%(req)s::uuid IS NULL OR request_id = %(req)s::uuid)
ORDER BY created_at DESC, id DESC LIMIT %(limit)s"""
_LIST_KEYS = ("created_at", "request_id", "run_id", "conversation_id", "client", "client_version", "tool_use_id",
              "tool", "command_class", "outcome", "interrupted", "gap_ms")


def _soft(conn: Any, sql: str, params: dict) -> list:
    """Rows, or [] when cc_tool_decisions does not exist yet (a read-only dashboard on an unmigrated database)."""
    try:
        import psycopg
        undefined: Any = psycopg.errors.UndefinedTable
    except ImportError:
        undefined = ()
    try:
        return conn.execute(sql, params).fetchall()
    except undefined:
        conn.rollback()
        return []


def fetch_decisions(conn: Any, since: Any = None, run_ids: Any = None, limit: int = DECISION_ROWS) -> list:
    """Decision rows for the Advisor (newest first, capped), each with proposal_usd: what the response that proposed
    a refused call cost (None for other outcomes or an unknown proposer)."""
    from context_compiler.llm_usage import priced_cost
    params = {"since": since, "ids": [str(i) for i in run_ids] if run_ids is not None else None, "limit": int(limit)}
    out = []
    for (created_at, request_id, run_id, client, tool, cls, outcome, interrupted, gap_ms,
         model, inp, outp, cr, cw, cw1h) in _soft(conn, FETCH_SQL, params):
        usd = None
        if outcome in REFUSED and model is not None:  # None when the proposer's model has no price
            c = priced_cost(model, inp, outp, cr, cw, cw1h)
            usd = None if c is None else c["cost"]
        out.append({"created_at": created_at, "request_id": str(request_id), "run_id": str(run_id) if run_id else None,
                    "client": client, "tool": tool, "command_class": cls, "outcome": outcome,
                    "interrupted": bool(interrupted), "gap_ms": gap_ms, "proposal_usd": usd})
    return out


def summary(conn: Any, since: Any, client: Any = None, run_id: Any = None, run_ids: Any = None,
            run_set: Any = None) -> dict:
    """GET /api/tool-decisions/summary: counts by outcome and by (outcome, tool), the refusal rate and the gap
    percentiles of requests whose calls were all approved. Zero counts when the table does not exist. by_tool holds
    raw local tool names (MCP server and tool names as the client sent them): any UI renders them as text only.

    `failed` is the number of rows with outcome `failed`: every tool result marked as an error that no refusal
    pattern matched. That is mostly tools that ran and failed (a non-zero exit, a missing file), plus any refusal
    whose wording the classifier does not know yet; it is not a count of unrecognised refusals alone. (It was
    called `unclassified_errors` before release; the classifier's per-request count of the same rows keeps that
    name.)"""
    p = {"since": since, "client": client, "run": run_id, "runs": list(run_ids) if run_ids is not None else None,
         "limit": SUMMARY_TOOLS}
    from context_compiler.catalog_store import run_set_clause
    clause, set_params = run_set_clause(run_set)  # a view level: only the decisions of the runs inside its run set
    p.update(set_params)
    totals = {o: int(n) for o, n in _soft(conn, TOTALS_SQL.replace("{SET}", clause), p)}
    by_tool = [{"tool": t, "outcome": o, "n": int(n)} for o, t, n in _soft(conn, BY_TOOL_SQL.replace("{SET}", clause), p)]
    gap = _soft(conn, GAP_SQL.replace("{SET}", clause), p)
    p50, p95, n = gap[0] if gap else (None, None, 0)
    total = sum(totals.values())
    refused = sum(totals.get(o, 0) for o in REFUSED)
    first = _soft(conn, FIRST_SQL, {})
    first_at = first[0][0] if first and first[0][0] else None
    return {"since": since.isoformat(), "client": client,
            # the first decision ever recorded (the page says "data starts ..."), and whether by_tool was cut
            "first_at": first_at.isoformat() if first_at else None,
            "by_tool_cap": SUMMARY_TOOLS, "by_tool_truncated": len(by_tool) >= SUMMARY_TOOLS, "run_id": run_id, "total": total, "by_outcome": totals,
            "by_tool": by_tool, "rejection_rate": round(refused / total, 4) if total else None,
            "failed": totals.get("failed", 0),  # tool errors + unknown refusal wordings: see the docstring
            "gap_ms": {"p50": round(float(p50), 1) if p50 is not None else None,
                       "p95": round(float(p95), 1) if p95 is not None else None, "requests": int(n or 0),
                       "label": "approval + tool run + client time (requests whose calls were all approved)"}}


def list_rows(conn: Any, run_id: Any = None, request_id: Any = None, limit: int = LIST_LIMIT) -> dict:
    """GET /api/tool-decisions: the rows of one run or one request, newest first, capped at limit. Rows hold raw
    local values (tool names, conversation ids, client versions): any UI renders them as text only, and they never
    go to the export (the export reads its own catalogued fields)."""
    got = _soft(conn, LIST_SQL, {"run": run_id, "req": request_id, "limit": int(limit) + 1})
    rows = []
    for r in got[:limit]:
        d = dict(zip(_LIST_KEYS, r))
        d["created_at"] = d["created_at"].isoformat()
        d["request_id"] = str(d["request_id"])
        d["run_id"] = str(d["run_id"]) if d["run_id"] else None
        rows.append(d)
    return {"rows": rows, "truncated": len(got) > limit}
