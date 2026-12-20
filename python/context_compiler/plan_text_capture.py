"""Opt-in capture of plan and todo item text (default OFF): the settings and the capture step. Thin: Rust decides.

Same shape and same store as the command capture (tool_command_capture.py): two additive nullable columns of
`cc_privacy_settings`, a workspace row's `capture_plan_text` (default false) and the `org` row's
`allow_plan_text_capture` (the floor, default true; false forbids it, refused as `below_floor`). A row made only for
these flags has mode '' (not a mode: `privacy_mode.read_settings` skips it).

Titles are stored only when ALL hold: CC_PROXY_STORE_CONTENT is on (the interceptor has a content store), the request
may store content, the floor allows it and the workspace setting is on. Then: the item titles are read by Rust and
credential values in them replaced one way (`_core.plan_titles`, the command scrubber), the secret guard runs over them (`secret_guard_detect` + `secret_guard_decide`), the existing
content path stores them under the run's privacy mode (Standard redacted, Encrypted ciphertext, Sealed a marker), and a
value the guard still sees as a secret afterwards is not stored. Any failure stores nothing. Logs carry no text. The
structure rows (`cc_plan_snapshots`: counts only) are written regardless of this setting.

The proxy reads the setting through a 3-second cache, so a disable (or a floor forbid) takes effect within 3 s. Enabling
and allowing need their audit row first (503 without it); disabling and forbidding apply even when the audit log is
down (best-effort record), as in the command capture.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

from context_compiler import _core

logger = logging.getLogger(__name__)

SOURCE_TYPE = "plan_text"  # cc_content.source_type; packet_id = the plan tool span id (the link to the snapshot)
CAPTURE_FIELD = "capture_plan_text"
ALLOW_FIELD = "allow_plan_text_capture"
ACTION_PREFIX = "plan_text_capture"
_TTL_S = 3.0

SCHEMA_SQL = """
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_privacy_settings' AND column_name = 'capture_plan_text') THEN
        ALTER TABLE cc_privacy_settings ADD COLUMN IF NOT EXISTS capture_plan_text BOOLEAN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_privacy_settings' AND column_name = 'allow_plan_text_capture') THEN
        ALTER TABLE cc_privacy_settings ADD COLUMN IF NOT EXISTS allow_plan_text_capture BOOLEAN;
    END IF;
END $$"""


class CaptureChangeError(Exception):
    """A refused change; `code` is fixed and machine-readable (as privacy_mode.PrivacyChangeError)."""

    def __init__(self, code: str, reason: str, status: int = 403):
        super().__init__(code)
        self.code, self.reason, self.status = code, reason, status


def read_capture(conn: Any) -> Tuple[bool, Dict[str, bool]]:
    """(floor allows, {workspace: on}) from cc_privacy_settings. Missing values: floor allows, workspace off."""
    floor, on = True, {}
    rows = conn.execute("SELECT scope, capture_plan_text, allow_plan_text_capture FROM cc_privacy_settings").fetchall()
    for scope, cap, allow in rows:
        if scope == "org":
            floor = allow is not False
        elif cap is not None:
            on[scope] = bool(cap)
    return floor, on


def preview_change(conn: Any, *, scope: str, field: str, value: Any) -> Dict[str, Any]:
    """Judge a change without writing it. field: capture_plan_text (a workspace) | allow_plan_text_capture (scope
    'org'). Raises CaptureChangeError."""
    scope = (scope or "").strip()
    if not isinstance(value, bool):
        raise CaptureChangeError("bad_value", "Send true or false.", 400)
    if not scope or len(scope) > 64:
        raise CaptureChangeError("bad_scope", "Give the org or a workspace id.", 400)
    floor, on = read_capture(conn)
    if field == ALLOW_FIELD:
        if scope != "org":
            raise CaptureChangeError("bad_scope", "The floor is set on the org.", 400)
        return {"scope": scope, "field": field, "from": floor, "to": value}
    if field != CAPTURE_FIELD:
        raise CaptureChangeError("bad_field", "Unknown setting.", 400)
    if scope == "org":
        raise CaptureChangeError("bad_scope", "Plan text capture is set per workspace.", 400)
    if value and not floor:
        raise CaptureChangeError("below_floor", "The org floor forbids plan text capture.", 403)
    return {"scope": scope, "field": field, "from": on.get(scope, False), "to": value}


def apply_change(conn: Any, *, scope: str, field: str, value: bool, actor: str) -> Dict[str, Any]:
    """Re-judge and write (the caller audit-logs first and commits)."""
    r = preview_change(conn, scope=scope, field=field, value=value)
    col = ALLOW_FIELD if r["field"] == ALLOW_FIELD else CAPTURE_FIELD  # two fixed names, never caller text
    conn.execute(f"""INSERT INTO cc_privacy_settings (scope, mode, updated_by, {col}) VALUES (%s, '', %s, %s)
                     ON CONFLICT (scope) DO UPDATE SET {col} = EXCLUDED.{col}, updated_at = NOW(),
                       updated_by = EXCLUDED.updated_by""", (r["scope"], (actor or "unknown")[:255], value))
    return r


def view(conn: Any) -> Dict[str, Any]:
    floor, on = read_capture(conn)
    return {"floor_allows": floor, "workspaces": on}


# ── runtime: is it on for a workspace (cached; any failure is OFF) ──────────────────────────────

_source: Optional[Callable[[], Tuple[bool, Dict[str, bool]]]] = None
_cache: Optional[Tuple[bool, Dict[str, bool]]] = None
_at = 0.0
_lock = threading.Lock()


def set_settings_source(fn: Optional[Callable[[], Tuple[bool, Dict[str, bool]]]]) -> None:
    """Override where the settings come from (tests); None = the privacy resolver's database connection."""
    global _source, _cache, _at
    with _lock:
        _source, _cache, _at = fn, None, 0.0


def _read() -> Tuple[bool, Dict[str, bool]]:
    if _source is not None:
        return _source()
    from context_compiler import privacy_mode
    get_conn = getattr(privacy_mode.get_resolver(), "_get_conn", None)
    if get_conn is None:
        return True, {}  # no database: nothing is on
    with get_conn() as conn:
        return read_capture(conn)


def enabled(workspace: Optional[str]) -> bool:
    """True only when the floor allows it and the workspace's setting is on. Fail closed: an error is OFF."""
    global _cache, _at
    from context_compiler import privacy_mode
    ws = workspace or privacy_mode.WS_DEFAULT
    with _lock:
        try:
            if _cache is None or time.monotonic() - _at >= _TTL_S:
                _cache, _at = _read(), time.monotonic()
            floor, on = _cache
        except Exception as e:
            logger.warning("plan text capture setting unreadable (%s): off", type(e).__name__)
            _cache = None
            return False
    return bool(floor) and on.get(ws) is True


def guarded_text(tool_name: str, tool_input: Any) -> Optional[str]:
    """The item titles (one per line) after the secret guard, or None (not a plan tool, no titles, or the guard could
    not clear them)."""
    try:
        raw = _core.plan_titles(str(tool_name), json.dumps(tool_input if tool_input is not None else {}))
        titles = json.loads(raw) if raw else None
        if not titles:
            return None
        text = "\n".join(str(t) for t in titles)
        det = _core.secret_guard_detect(text, False)
        if not det.get("scanned", False):
            return None  # unscanned: never stored
        d = _core.secret_guard_decide(None, True, int(det["secrets_count"]), "redact")
        if d.get("blocked"):
            return None
        return text
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        logger.warning("plan text capture guard failed (%s): nothing stored", type(e).__name__)
        return None


def capture(cc: Any, span_id: str, tool_name: str, tool_input: Any, workspace: str = "") -> bool:
    """Store one plan tool call's item titles in cc_content under the run's privacy mode when every condition holds.
    Returns whether a row was emitted. Never raises."""
    try:
        if getattr(cc, "_content_store", None) is None or getattr(cc, "_request_no_content", False):
            return False  # CC_PROXY_STORE_CONTENT off, or this request may not store content
        from context_compiler import privacy_mode
        ws = workspace or privacy_mode.WS_DEFAULT
        if not enabled(ws):
            return False
        text = guarded_text(tool_name, tool_input)
        if text is None:
            return False
        mode = privacy_mode.current_mode(ws)
        from context_compiler.content_protect import protect_pair
        safe = protect_pair(text, text, mode=mode)  # Standard: the Rust storage gate, one-way, no vault
        if safe is None:
            return False
        if mode == "standard":  # belt and braces: a value the guard still sees as a secret is not stored
            det = _core.secret_guard_detect(safe.original, False)
            if not det.get("scanned", False) or int(det["secrets_count"]) > 0:
                return False
        cc._emit_content_to_sinks(span_id, SOURCE_TYPE, str(tool_name)[:255], safe.original, safe.compressed, 0, 0,
                                  protection=safe.protection, restorable=False)
        return True
    except BaseException as e:
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        logger.warning("plan text capture failed (%s): nothing stored", type(e).__name__)
        return False


__all__ = ["ACTION_PREFIX", "ALLOW_FIELD", "CAPTURE_FIELD", "SOURCE_TYPE", "CaptureChangeError", "apply_change",
           "capture", "enabled", "guarded_text", "preview_change", "read_capture", "set_settings_source", "view"]
