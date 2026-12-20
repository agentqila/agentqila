"""cc_context_manifest: one row per proxied request with its context units (workbench M2a, roadmap D0), and the context
diff of two such rows. Thin wrapper: the unit ids, keyed fingerprints, actions and the diff are cc-manifest's
(`_core.context_units_record`, `_core.context_units_diff`); this module only moves JSON in and out of Postgres.

Rows hold position labels, coarse kinds, estimated token counts and keyed digests only, never text, names, paths or
tool_use ids. The key is the installation secret (CC_SECRET_KEY or the dashboard secret file); without one the row
still records tokens and actions, with no fingerprints.

Kept identical to the block appended to metrics/schema.sql (a test checks it). Additive and idempotent; every read and
write treats a missing table as "no data".

A diff shows what changed between two compiles and what each request's outcome was ("no data" where unknown). It
never claims a cause: the strongest wording is "suspected context problem".
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

CONTEXT_UNITS_DDL = """
-- Context units per request (workbench M2a): keyed fingerprints, token estimates and actions, never text.
CREATE TABLE IF NOT EXISTS cc_context_manifest (
    request_id      UUID PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    workspace_id    VARCHAR(64) NOT NULL DEFAULT '',
    conversation_id VARCHAR(64) NOT NULL DEFAULT '',
    run_id          UUID,
    keyed           BOOLEAN NOT NULL DEFAULT FALSE,
    response_ok     BOOLEAN,
    units           JSONB NOT NULL DEFAULT '[]',
    referenced      JSONB NOT NULL DEFAULT '[]',
    key_id          VARCHAR(8),
    truncated       BOOLEAN NOT NULL DEFAULT FALSE,
    dropped         INTEGER NOT NULL DEFAULT 0
);
ALTER TABLE cc_context_manifest ADD COLUMN IF NOT EXISTS dropped INTEGER NOT NULL DEFAULT 0;
ALTER TABLE cc_context_manifest ADD COLUMN IF NOT EXISTS key_id VARCHAR(8);
ALTER TABLE cc_context_manifest ADD COLUMN IF NOT EXISTS truncated BOOLEAN NOT NULL DEFAULT FALSE;
CREATE INDEX IF NOT EXISTS idx_context_manifest_conv ON cc_context_manifest(conversation_id, created_at);
CREATE INDEX IF NOT EXISTS idx_context_manifest_run ON cc_context_manifest(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_context_manifest_previous ON cc_context_manifest(workspace_id, run_id, conversation_id, created_at);
"""

INSERT_SQL = ("INSERT INTO cc_context_manifest (request_id, created_at, workspace_id, conversation_id, run_id, keyed, "
              "response_ok, units, referenced, key_id, truncated, dropped) VALUES (%(request_id)s::uuid, to_timestamp(%(created_at)s), "
              "%(workspace_id)s, %(conversation_id)s, %(run_id)s::uuid, %(keyed)s, %(response_ok)s, %(units)s::jsonb, "
              "%(referenced)s::jsonb, %(key_id)s, %(truncated)s, %(dropped)s) ON CONFLICT (request_id) DO NOTHING")

MAX_UNITS = 2000  # a pathological body records its first 2000 slots
#: Slot text one trace may hold until the writer reduces it to metadata (an unchanged slot counts once).
MAX_TEXT_BYTES = 8 * 1024 * 1024
#: The one answer for a request that was not recorded, belongs to another workspace, or whose table is missing
#: (no existence oracle).
NO_DATA = {"verdict": "no data",
           "notes": ["no context units for this request that you can read (recorded only by a proxy with this slice, "
                     "from its restart on)"]}


def _core():
    from context_compiler import _core as core
    return core


def _missing_table(e: BaseException) -> bool:
    return getattr(e, "sqlstate", None) == "42P01"


def build_row(trace: Any, secret: Optional[bytes], workspace: str = "", referenced: Optional[list] = None) -> Optional[dict]:
    """The cc_context_manifest row of a trace's collected units (TraceRecorder.context_unit), or None when it has none
    or the core lacks the binding. The texts are dropped here: only the core's metadata leaves."""
    inputs = [{**u, "after": u["before"] if u.get("after") is None else u["after"]}
              for u in list(getattr(trace, "context_units", None) or ())[:MAX_UNITS]]
    fn = getattr(_core(), "context_units_record", None)
    if not inputs or not callable(fn):
        return None
    key = secret if isinstance(secret, (bytes, bytearray)) and len(secret) == 32 else None
    refs = [str(r) for r in (referenced if referenced is not None else getattr(trace, "context_refs", ()) or ()) if r]
    out = json.loads(fn(bytes(key) if key else None, workspace or "", json.dumps(inputs), json.dumps(refs)))
    return {"request_id": trace.request_id, "created_at": getattr(trace, "started_at", None) or time.time(),
            "workspace_id": (workspace or "")[:64], "conversation_id": (getattr(trace, "conversation_id", "") or "")[:64],
            "run_id": getattr(trace, "run_id", None), "keyed": bool(out["keyed"]),
            "response_ok": getattr(trace, "response_ok", None), "units": out["units"], "referenced": out["referenced"],
            "key_id": out.get("key_id"), "truncated": bool(getattr(trace, "context_truncated", False)),
            "dropped": int(getattr(trace, "context_dropped", 0) or 0)}


def turn_ref_input(messages: Any) -> dict:
    """Project only roles and tool-call references, never message text or arguments.

    Anthropic needs the final two messages. Parallel OpenAI tool results need
    their preceding assistant call; Responses uses input item call IDs.
    """
    if isinstance(messages, dict):
        if isinstance(messages.get("input"), list):
            return {"input": [{"type": item.get("type", ""), "call_id": item.get("call_id", "")}
                              for item in messages["input"] if isinstance(item, dict)]}
        messages = messages.get("messages")
    if isinstance(messages, list) and (not messages or not isinstance(messages[-1], dict) or messages[-1].get("role") != "tool"):
        messages = messages[-2:]
    out = []
    for m in (messages if isinstance(messages, list) else []):
        if not isinstance(m, dict):
            continue
        blocks = []
        content = m.get("content")
        for b in (content if isinstance(content, list) else []):
            if isinstance(b, dict) and b.get("type") == "tool_use" and isinstance(b.get("id"), str):
                blocks.append({"type": "tool_use", "id": b["id"][:256]})
            elif isinstance(b, dict) and b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str):
                blocks.append({"type": "tool_result", "tool_use_id": b["tool_use_id"][:256]})
        slim = {"role": m.get("role") if isinstance(m.get("role"), str) else "", "content": blocks}
        if isinstance(m.get("tool_call_id"), str):
            slim["tool_call_id"] = m["tool_call_id"]
        if isinstance(m.get("tool_calls"), list):
            slim["tool_calls"] = [{"id": call["id"]} for call in m["tool_calls"]
                                  if isinstance(call, dict) and isinstance(call.get("id"), str)]
        out.append(slim)
    return {"messages": out}


def insert(conn: Any, row: dict) -> bool:
    """Insert one row; False (nothing written) when the table is missing."""
    params = {**row, "units": json.dumps(row["units"]), "referenced": json.dumps(row["referenced"])}
    try:
        conn.execute(INSERT_SQL, params)
        return True
    except Exception as e:
        if _missing_table(e):
            return False
        raise


def read(conn: Any, request_id: str, workspaces: Optional[list] = None) -> Optional[dict]:
    """One request's row (None: not recorded, not in `workspaces`, or the table is missing). `workspaces` None = no
    filter: only when the dashboard applies no scope (local mode) or the caller's scope is `all` (an org admin);
    every other reader, an org-wide one included, passes its own workspace."""
    sql = ("SELECT request_id::text, workspace_id, conversation_id, keyed, response_ok, units, referenced, key_id, "
           "dropped "
           "FROM cc_context_manifest WHERE request_id = %s::uuid"
           + (" AND workspace_id = ANY(%s)" if workspaces is not None else ""))
    try:
        rows = conn.execute(sql, (request_id,) if workspaces is None else (request_id, list(workspaces))).fetchall()
    except Exception as e:
        if _missing_table(e):
            return None
        raise
    if not rows:
        return None
    rid, ws, conv, keyed, ok, units, refs, key_id, dropped = rows[0]
    as_list = (lambda v: json.loads(v) if isinstance(v, str) else list(v or []))
    return {"request_id": rid, "workspace_id": ws, "conversation_id": conv, "keyed": bool(keyed), "response_ok": ok,
            "units": as_list(units), "referenced": as_list(refs), "key_id": key_id, "dropped": int(dropped or 0)}


def stage_deltas(conn: Any, request_id: str) -> list:
    """Per-stage token deltas of a request from cc_trace_steps ([] when none or the table is missing)."""
    try:
        rows = conn.execute("SELECT component, action, tokens_before, tokens_after FROM cc_trace_steps "
                            "WHERE request_id = %s::uuid ORDER BY seq", (request_id,)).fetchall()
    except Exception as e:
        if _missing_table(e):
            return []
        raise
    return [{"component": c, "action": a, "tokens_before": int(tb or 0), "tokens_after": int(ta or 0)}
            for c, a, tb, ta in rows]


def _outcome(ok: Any) -> str:
    """The proxy's delivery outcome of a request. `response_ok` is True only when the upstream answered < 400 and
    the reply reached the client in full; False also covers paths that never set it, so it is never called a
    failure here. The task outcome (did the agent succeed) is not recorded: no data."""
    return "no data" if ok is None else ("delivered" if ok else "not confirmed delivered")


def diff_rows(a: dict, b: dict) -> dict:
    """The context diff of two rows (A = baseline, B = the turn under suspicion), with each side's outcome."""
    side = lambda r: json.dumps({"units": r["units"], "referenced": r["referenced"], "keyed": r["keyed"],
                                 "key_id": r.get("key_id")})
    out = json.loads(_core().context_units_diff(side(a), side(b)))
    for name, r in (("A", a), ("B", b)):
        n = int(r.get("dropped") or 0)
        if n:
            out.setdefault("notes", []).append(f"{n} units dropped by the recording cap on side {name}: missing units "
                                               "may be cap artifacts")
    out.update(request_a=a.get("request_id"), request_b=b.get("request_id"),
               outcome_a=_outcome(a.get("response_ok")), outcome_b=_outcome(b.get("response_ok")),
               token_figures="est.: ceil(bytes / 4) per slot, not a tokenizer count")
    return out


def diff(conn: Any, request_a: str, request_b: str, workspaces: Optional[list] = None) -> dict:
    """The context diff of two recorded requests the caller may read (`workspaces`; None = no filter, only for no
    scope or scope `all`). One answer,
    NO_DATA, when either is not recorded, not the caller's, or the table is missing: no existence oracle. Stage
    deltas are read only for requests whose manifest row passed the workspace filter."""
    a, b = read(conn, request_a, workspaces), read(conn, request_b, workspaces)
    if a is None or b is None:
        return json.loads(json.dumps(NO_DATA))
    out = diff_rows(a, b)
    out["stages_a"], out["stages_b"] = stage_deltas(conn, request_a), stage_deltas(conn, request_b)
    return out


def previous_diff(conn: Any, request_b: str, workspaces: Optional[list] = None) -> dict:
    """Compare the unique latest earlier recorded request in the same agent/conversation/workspace.

    No cross-agent fallback, UUID ordering as invented causality, or existence oracle.
    Equal latest timestamps are ambiguous and yield the same NO_DATA response.
    """
    sql = """WITH current_request AS (
        SELECT workspace_id,run_id,conversation_id,created_at FROM cc_context_manifest
        WHERE request_id=%s::uuid""" + (" AND workspace_id=ANY(%s)" if workspaces is not None else "") + """
        ), candidates AS (
        SELECT a.request_id,a.created_at FROM cc_context_manifest a JOIN current_request b
          ON a.workspace_id=b.workspace_id AND a.run_id=b.run_id AND a.conversation_id=b.conversation_id
        WHERE b.run_id IS NOT NULL AND b.conversation_id<>'' AND a.created_at<b.created_at)
        SELECT MIN(request_id::text) FROM candidates
        WHERE created_at=(SELECT MAX(created_at) FROM candidates) HAVING COUNT(*)=1"""
    try:
        row = conn.execute(sql, (request_b,) if workspaces is None else (request_b, list(workspaces))).fetchone()
    except Exception as error:
        if _missing_table(error):
            return json.loads(json.dumps(NO_DATA))
        raise
    return diff(conn, row[0], request_b, workspaces) if row and row[0] else json.loads(json.dumps(NO_DATA))
