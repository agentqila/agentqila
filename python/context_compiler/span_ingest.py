"""Span-step ingestion: OTLP/HTTP JSON spans from the span SDK (or any exporter) written as `cc_trace_steps` rows.

The mapping, caps and privacy scrub are the Rust core's (`_core.otlp_map`, cc_observe::spans); this module only calls
it, claims each span once per workspace (a retry writes nothing twice) and inserts the rows. Content-free: refusals are
fixed codes and nothing here reads an attribute value.
"""
from __future__ import annotations

import json
from typing import Any

from context_compiler import _core
from context_compiler.secret_redact import redact_secrets

#: Whole-body refusals of the mapper -> HTTP status.
REFUSALS = {"too_large": 413, "too_many_spans": 413, "bad_json": 400, "bad_body": 400, "core_panic": 503}
#: Claim keys share cc_otlp_spans_seen with the run importer; this prefix keeps the two apart.
CLAIM_PREFIX = "s:"
#: The most body bytes one call accepts (the core refuses the same size: cc_observe::spans::MAX_BODY_BYTES).
MAX_BODY = 1024 * 1024

#: ORDER BY of one trace's steps. Span-SDK rows carry their start time (`detail.start_unix_nano`), so a trace exported in
#: several bodies (children flushed before their parent) reads in start order; other rows have none and read by `seq`.
STEP_ORDER_SQL = ("(CASE WHEN detail->>'start_unix_nano' ~ '^[0-9]{1,20}$' THEN (detail->>'start_unix_nano')::numeric END) "
                  "NULLS FIRST, seq, id")

_INSERT = """INSERT INTO cc_trace_steps (request_id, conversation_id, agent_id, span_id, seq, component, action,
    decision, tokens_before, tokens_after, duration_ms, detail, run_id, turn_seq)
    VALUES (%(request_id)s, '', %(agent_id)s, %(span_id)s, %(seq)s, %(component)s, %(action)s, %(decision)s,
    %(tokens_before)s, %(tokens_after)s, %(duration_ms)s, %(detail)s::jsonb, NULL, NULL)"""


def map_body(workspace: str, body: bytes, store_content: bool) -> dict:
    """`{"rows", "rejected"}` or `{"error": code}` for one request body."""
    try:
        return json.loads(_core.otlp_map(workspace, bytes(body), bool(store_content)))
    except Exception:  # noqa: BLE001 - an old core without the op: a fixed code, never the exception text
        return {"error": "core_panic"}


def write_steps(conn: Any, workspace: str, mapped: dict) -> tuple:
    """Claims the mapped spans and inserts the rows not seen before, in the caller's transaction. Returns
    `(accepted, duplicates)`."""
    rows = mapped.get("rows") or []
    if not rows:
        return 0, 0
    keys = sorted({(r["otlp_trace_id"], CLAIM_PREFIX + r["otlp_span_id"]) for r in rows})
    claimed = conn.execute(
        """INSERT INTO cc_otlp_spans_seen (workspace_id, trace_id, span_id)
           SELECT %s, u.t, u.s FROM unnest(%s::text[], %s::text[]) AS u(t, s)
           ON CONFLICT (workspace_id, trace_id, span_id) DO NOTHING RETURNING trace_id, span_id""",
        (workspace, [t for t, _ in keys], [s for _, s in keys])).fetchall()
    fresh = {(str(t).strip(), str(s)) for t, s in claimed}
    out = []
    for r in rows:
        if (r["otlp_trace_id"], CLAIM_PREFIX + r["otlp_span_id"]) not in fresh:
            continue
        detail = r["detail"] if isinstance(r["detail"], dict) else {}
        out.append({
            "request_id": r["request_id"], "span_id": r["span_id"], "seq": int(r["seq"]),
            "agent_id": str(detail.get("service") or "")[:255], "component": r["component"], "action": r["action"],
            "decision": redact_secrets(str(r["decision"]))[:500], "tokens_before": int(r["tokens_before"]),
            "tokens_after": int(r["tokens_after"]), "duration_ms": float(r["duration_ms"]),
            "detail": redact_secrets(json.dumps(detail, default=str, ensure_ascii=False))})
    if out:
        with conn.cursor() as cur:
            cur.executemany(_INSERT, out)
    return len(out), len(rows) - len(out)
