"""Preview before acting (wireframe `preview_wireframe`): the thin wrapper around `cc_analytics::preview`.

Rust simulates the fix (`_core.preview_op`): every threshold, formula, edge state and word is there. This module only
reads the recorded rows the simulation needs, prices each request's input side with the install's price table, calls the
core and keeps the answer with the action (`cc_action_previews`).

Rows read, all recorded by the proxy and none of them content:

* `cc_llm_usage`: tokens per request (uncached input, cache read, cache write).
* `cc_context_manifest`: per request the tool-result units (keyed unit id, estimated sent tokens, keyed reference) and the
  keyed references the current turn points at.

In shared mode the read is driven from the manifest rows of the caller's workspace (the usage table has no workspace key),
so requests recorded without a manifest are not visible there; a local install reads every request.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: Most requests read for one preview (the newest). A window with more is cut and the answer says so.
ROW_CAP = 20000

_TOOL_UNITS = ("(SELECT COALESCE(jsonb_agg(jsonb_build_object('unit_id', x->>'unit_id', 'kind', x->>'kind', "
               "'ref_key', x->>'ref_key', 'tokens_after', COALESCE((x->>'tokens_after')::int, 0))), '[]'::jsonb) "
               "FROM jsonb_array_elements(m.units) x WHERE x->>'kind' = 'tool')")
_COLS = ("EXTRACT(EPOCH FROM u.created_at), u.agent_id, u.model, u.input_tokens, u.cache_read_tokens, u.cache_write_tokens, "
         "u.cache_write_1h_tokens, u.estimated, m.request_id IS NOT NULL, m.conversation_id, m.keyed, m.truncated, m.dropped, "
         f"m.referenced, {_TOOL_UNITS}, u.request_id::text")
#: A local install: every usage row of the window, the manifest when there is one.
LOCAL_SQL = (f"SELECT {_COLS} FROM cc_llm_usage u LEFT JOIN cc_context_manifest m ON m.request_id = u.request_id "
             "WHERE u.created_at >= to_timestamp(%s) ORDER BY u.created_at DESC LIMIT %s")
#: Shared mode: the caller's workspace's manifest rows only.
SHARED_SQL = (f"SELECT {_COLS} FROM cc_context_manifest m JOIN cc_llm_usage u ON u.request_id = m.request_id "
              "WHERE m.workspace_id = %s AND u.created_at >= to_timestamp(%s) ORDER BY u.created_at DESC LIMIT %s")
INSERT_SQL = ("INSERT INTO cc_action_previews (workspace_id, action_key, fix, window_days, scope, state, requests_in_scope, "
              "replayed, predicted_low_usd_week, predicted_high_usd_week, confidence, result, created_by) "
              "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s) RETURNING id")


def _core(core: Any = None) -> Any:
    if core is not None:
        return core if hasattr(core, "preview_op") else None
    try:
        from context_compiler import _core as c
    except Exception:  # noqa: BLE001
        return None
    return c if hasattr(c, "preview_op") else None


def op(payload: dict, core: Any = None) -> dict:
    """One call of the Rust preview op; `{"ok": False, "refusal": {"code": "no_core"}}` when the build lacks it."""
    c = _core(core)
    if c is None:
        return {"ok": False, "refusal": {"code": "no_core"}}
    return json.loads(c.preview_op(json.dumps(payload, default=str)))


def fix_for_action(action_key: str, core: Any = None) -> Optional[str]:
    """The fix kind an action offers a preview for, or None (Rust decides)."""
    out = op({"op": "fix_for_action", "action_key": action_key}, core)
    return out.get("fix") if out.get("ok") else None


def _price(model: str, r: tuple) -> tuple:
    """(input-side USD of the request, USD per cache-read token): the install's price table, never a guess."""
    from context_compiler.cost_tracker import get_pricing
    from context_compiler.llm_usage import cost_parts
    p = cost_parts(model or "", int(r[3] or 0), 0, int(r[4] or 0), int(r[5] or 0), int(r[6] or 0))
    return float(p["input"] + p["cache_read"] + p["cache_write"]), float(get_pricing(model or "")["cached_input"]) / 1e6


def _json(v: Any) -> Any:
    return json.loads(v) if isinstance(v, (str, bytes)) else v


def shape_rows(rows: list) -> list:
    """Query rows as the Rust `Req` records (no maths, only the shape and the price lookups)."""
    out = []
    for r in rows:
        usd, per_tok = _price(r[2], r)
        req = {"ts_ms": int(float(r[0]) * 1000), "agent_id": r[1] or "", "has_usage": not bool(r[7]),
               "input_tokens": int(r[3] or 0), "cache_read_tokens": int(r[4] or 0), "cache_write_tokens": int(r[5] or 0),
               "input_usd": usd, "cache_read_usd_per_token": per_tok, "conversation_id": r[9] or "",
               "request_id": str(r[15]) if len(r) > 15 and r[15] else ""}
        if r[8]:
            req["manifest"] = {"keyed": bool(r[10]), "truncated": bool(r[11]), "dropped": int(r[12] or 0),
                               "referenced": [str(x) for x in (_json(r[13]) or ())], "units": _json(r[14]) or []}
        out.append(req)
    return out


def gather(conn: Any, window_days: int, now_s: float, shared_workspace: Optional[str] = None, cap: int = ROW_CAP) -> tuple:
    """(request records, truncated): the newest `cap` requests of the window. `estimated` usage rows (the proxy's own
    guess, not the provider's tokens) are not counted as usage."""
    since = now_s - window_days * 86400
    if shared_workspace is None:
        rows = conn.execute(LOCAL_SQL, (since, cap + 1)).fetchall()
    else:
        rows = conn.execute(SHARED_SQL, (shared_workspace, since, cap + 1)).fetchall()
    return shape_rows(rows[:cap]), len(rows) > cap


def simulate(requests: list, fix: str, window_days: int, scope: str, truncated: bool = False,
             blocked_by: Optional[dict] = None, core: Any = None) -> dict:
    """The Rust preview over the gathered requests: `{"ok": True, "result": {...}}` or a refusal."""
    return op({"op": "simulate", "fix": fix, "window_days": window_days, "scope": scope, "requests": requests,
               "rows_truncated": truncated, "blocked_by": blocked_by}, core)


def save(conn: Any, workspace: str, action_key: str, result: dict, actor: str) -> Optional[int]:
    """Keep a preview with its action. Returns the row id."""
    saves = result.get("saves") or {}
    conf = (result.get("confidence") or {}).get("value")
    row = conn.execute(INSERT_SQL, (workspace, action_key, result.get("fix") or "", int(result.get("window_days") or 0),
                                    result.get("scope") or "workspace", result.get("state") or "",
                                    int(result.get("requests_in_scope") or 0), int(result.get("replayed") or 0),
                                    saves.get("low_usd_week"), saves.get("high_usd_week"), conf,
                                    json.dumps(result), actor[:128])).fetchone()
    return int(row[0]) if row else None
