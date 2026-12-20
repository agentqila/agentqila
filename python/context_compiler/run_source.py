"""Where a run came in (proxy, embedded, hybrid, gateway) and which facts this run actually carries.

`build(path, carries)` is pure: it turns the stored-fact flags into the plain-language list of what the run does NOT
carry and why, per dashboard surface. Only facts that are absent for THIS run are listed; nothing is listed from the
path alone. `read_carries(conn, ids, workspace, run_key)` reads the flags with existence checks (indexed by run id).
"""
from __future__ import annotations

from typing import Any, Optional

CARRIES = ("step_detail", "compression_stages", "timing", "context_manifest", "flight_events", "content", "spans",
           "structure_tree")
PATHS = ("proxy", "embedded", "hybrid", "gateway")
EMBEDDED_LIKE = ("embedded", "hybrid")

# (carry flag, surfaces, what, why, reason)
_ABSENT = (
    ("step_detail", ("Trace", "Warnings"), "Per-stage decision text, counts and durations",
     "The embedded SDK uploaded each pipeline step as component and action only for this run.", "not_uploaded"),
    ("compression_stages", ("Context", "Heat", "Advisor"), "Compression stages and tokens before and after per call",
     "No compression step with token counts was uploaded for this run, so there is nothing to chart or advise on.",
     "not_uploaded"),
    ("timing", ("Timeline", "Turns"), "Measured wall-clock timing",
     "Start and end times of an embedded run are the upload times, not measured call latency.", "not_uploaded"),
    ("context_manifest", ("Context",), "The context pieces of each call",
     "The context manifest is written by the proxy; the embedded SDK does not upload one.", "not_uploaded"),
    ("flight_events", ("Trace", "Replay"), "Flight-recorder events",
     "Flight events are captured by the proxy only.", "not_uploaded"),
    ("content", ("Turns", "Quality", "Trace", "Context"), "Prompt and reply text",
     "Not uploaded by the embedded SDK unless the workspace's content setting allows it.", "by_design_privacy"),
    ("spans", ("Spans",), "Tool and agent spans from client hooks",
     "Spans come from agent-client hooks the proxy sees; an embedded run reports its structure as an execution tree instead.",
     "not_applicable"),
)


def build(path: Optional[str], carries: dict) -> dict:
    """{path, carries, not_carried: [{surface, what, why, reason}]} for one run."""
    p = path if path in PATHS else None
    flags = {k: bool(carries.get(k)) for k in CARRIES}
    out: list = []
    if p is not None:
        for flag, surfaces, what, why, reason in _ABSENT:
            if flags[flag]:
                continue
            if p not in EMBEDDED_LIKE:
                # a proxy or gateway run: only the content rule is a statement about the source
                if flag != "content":
                    continue
                why = "Prompt and reply text is stored only when the workspace's content setting allows it (off by default)."
            for s in surfaces:
                out.append({"surface": s, "what": what, "why": why, "reason": reason})
    return {"path": p, "carries": flags, "not_carried": out}


def read_carries(conn: Any, ids: list, workspace: str = "", run_key: Optional[str] = None) -> dict:
    """The stored-fact flags of the run family `ids` (uuid strings). `run_key`: the run id as cc_exec_events keys it."""
    def one(sql: str, args: tuple) -> bool:
        try:
            return conn.execute(sql, args).fetchone() is not None
        except Exception as e:  # noqa: BLE001 - a table of an older install: the fact is not carried
            if type(e).__name__ not in ("UndefinedTable", "UndefinedColumn"):
                raise
            conn.rollback()
            return False
    a = (ids,)
    steps = "FROM cc_trace_steps WHERE run_id = ANY(%s::uuid[])"
    return {
        "step_detail": one(f"SELECT 1 {steps} AND (decision <> '' OR detail::text NOT IN ('{{}}', 'null') OR duration_ms > 0) LIMIT 1", a),
        "compression_stages": one(f"SELECT 1 {steps} AND action = 'applied' AND tokens_before > 0 AND component IN "
                                  "('compiler','dictionary','json_toon','html_extract','log_collapse','bm25_select','dedup','compression') LIMIT 1", a),
        "timing": one(f"SELECT 1 {steps} AND (detail::jsonb) ? 'timing' LIMIT 1", a),
        "context_manifest": one("SELECT 1 FROM cc_context_manifest WHERE run_id = ANY(%s::uuid[]) LIMIT 1", a),
        "flight_events": one("SELECT 1 FROM cc_flight_events WHERE run_id = ANY(%s::uuid[]) LIMIT 1", a),
        "content": one("SELECT 1 FROM cc_prompt_usage u JOIN cc_prompt_versions v ON v.hash = u.hash WHERE u.run_id = ANY(%s::uuid[]) AND v.text <> '' LIMIT 1", a),
        "spans": one("SELECT 1 FROM cc_spans WHERE run_id = ANY(%s::uuid[]) AND kind IN ('tool','agent') LIMIT 1", a),
        "structure_tree": bool(run_key) and one(
            "SELECT 1 FROM cc_exec_events WHERE workspace_id = %s AND run_id = %s::uuid LIMIT 1", (workspace, run_key)),
    }
