"""Automatic workflow capture from the proxy (plan 2026-11-11, slice 2).

Two halves:

* `note(trace, family, body)` runs on the request thread. It only reads the matched client profile's
  `workflow_capture` level and keeps a reference to the request bytes the client sent (immutable; no copy, no
  parsing, no hashing, no database).
* `write(trace, pool)` runs on the trace writer thread (`TraceWriter._run`). It resolves the effective mode with the
  privacy floor carried on the trace (P12), asks the Rust core (`workflow_capture`) what to write, and writes the
  version (only when the definition fingerprint changed for this workspace and agent) and the run's link to it.

Every decision is Rust's (`cc_safety::privacy::workflow_capture_effective`, `cc_manifest::workflow::capture`); this
module only gathers inputs and runs the SQL.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
import weakref
from typing import Any, Optional

logger = logging.getLogger(__name__)

FAMILIES = ("anthropic", "openai_responses")
CONTENT_DAYS = 30
METADATA_DAYS = 180
CONTENT_CAP_BYTES = 64 * 1024 * 1024
NOTICE_CAP = "content_cap_reached"
BODY_CAP_BYTES = 2 * 1024 * 1024        # CC_WORKFLOW_CAPTURE_MAX_BODY_BYTES (decision W18)
QUEUE_BUDGET_BYTES = 32 * 1024 * 1024   # CC_WORKFLOW_CAPTURE_QUEUE_BYTES: request bytes held for the writer
NOTICE_BODY = "capture_body_too_large"
NOTICE_BUDGET = "capture_queue_budget_exhausted"

_queued = 0
_qlock = threading.Lock()


def _release(n: int) -> None:
    global _queued
    with _qlock:
        _queued = max(0, _queued - n)


def queued_bytes() -> int:
    """Request bytes currently held for the writer by capture (tests, status)."""
    with _qlock:
        return _queued


def _reserve(n: int) -> bool:
    global _queued
    budget = _env_int("CC_WORKFLOW_CAPTURE_QUEUE_BYTES", QUEUE_BUDGET_BYTES, 0, 1 << 40)
    with _qlock:
        if _queued + n > budget:
            return False
        _queued += n
        return True


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default
    return min(max(v, lo), hi)


def retention() -> dict:
    """Admin settings (install environment): content days, metadata days, per-workspace content cap in bytes."""
    return {"content_days": _env_int("CC_WORKFLOW_CAPTURE_CONTENT_DAYS", CONTENT_DAYS, 1, 3650),
            "metadata_days": _env_int("CC_WORKFLOW_CAPTURE_METADATA_DAYS", METADATA_DAYS, 1, 3650),
            "content_cap_bytes": _env_int("CC_WORKFLOW_CAPTURE_CONTENT_CAP_BYTES", CONTENT_CAP_BYTES, 0, 1 << 40)}


def requested(trace: Any) -> Optional[str]:
    """The profile's workflow_capture level from the request's client resolution (Rust computed it); None = off."""
    res = getattr(trace, "client_resolution", None)
    if not isinstance(res, dict) or not res.get("applied"):
        return None
    lv = res.get("protection_levels")
    v = lv.get("workflow_capture") if isinstance(lv, dict) else None
    return v if v in ("metadata", "content") else None


def note(trace: Any, family: str, body: bytes) -> None:
    """Request thread: hand the run's definition source to the writer. A dict lookup, a size check, a counter and an
    attribute set (no parsing, no hashing). A body above the cap, or one that would overrun the queued-bytes budget,
    is not held: the writer records only a fixed notice code (decision W18)."""
    try:
        level = requested(trace)
        if level is None or family not in FAMILIES or not isinstance(body, (bytes, bytearray)):
            return
        n = len(body)
        if n > _env_int("CC_WORKFLOW_CAPTURE_MAX_BODY_BYTES", BODY_CAP_BYTES, 0, 1 << 34):
            trace.workflow_capture = (family, None, level, NOTICE_BODY, None)
            return
        if not _reserve(n):
            trace.workflow_capture = (family, None, level, NOTICE_BUDGET, None)
            return
        # released by the writer once it has read the body, or when the trace is dropped (queue full, never submitted)
        trace.workflow_capture = (family, body, level, None, weakref.finalize(trace, _release, n))
    except Exception:
        pass


def release(trace: Any) -> None:
    """Give back the queued bytes of this trace's capture (idempotent) and drop the body reference."""
    item = getattr(trace, "workflow_capture", None)
    trace.workflow_capture = None
    if isinstance(item, tuple) and len(item) == 5 and item[4] is not None:
        item[4]()


def _workspace(trace: Any) -> str:
    from context_compiler.privacy_mode import WS_DEFAULT
    ident = getattr(trace, "identity", None)
    ws = ident.get("workspace") if isinstance(ident, dict) and not ident.get("unattributed") else None
    return str(ws or WS_DEFAULT)[:64]


def _agent(trace: Any) -> str:
    res = getattr(trace, "client_resolution", None)
    client = res.get("client") if isinstance(res, dict) else None
    return str(getattr(trace, "agent_id", "") or client or "unknown")[:255]


def workflow_id(workspace: str, agent: str) -> str:
    """One captured workflow per workspace and agent (a stable id; the agent name is not stored)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "cc-workflow-capture:" + workspace + "\0" + agent))


def _flag_level(v: Any) -> Optional[str]:
    return v if v in ("on", "off") else None


def content_storage_levels(trace: Any, workspace: str) -> list:
    """content_storage over install floor > organization > workspace > client profile (the same levels the proxy's
    other privacy settings use). Install: CC_PROXY_STORE_CONTENT; workspace: the Protection override (cached,
    narrow-only, fail closed); profile: its own level from the core."""
    from context_compiler import protection_settings as ps
    floor = ps.install_floor()["content_storage"]
    ws_off = ps.workspace_limits(workspace).get("store_content") is False
    res = getattr(trace, "client_resolution", None)
    lv = res.get("protection_levels") if isinstance(res, dict) else None
    prof = _flag_level(lv.get("content_storage")) if isinstance(lv, dict) else None
    return [floor, None, "off" if ws_off else None, prof]


def capture_above() -> Optional[str]:
    """The install level for workflow_capture (CC_WORKFLOW_CAPTURE: off|metadata|content; unset = nothing set).
    A profile can only tighten below it."""
    v = (os.environ.get("CC_WORKFLOW_CAPTURE") or "").strip().lower()
    return v if v in ("off", "metadata", "content") else None


def effective_mode(trace: Any, level: Optional[str], workspace: str) -> tuple:
    """(mode, refusal code or None) over the privacy mode in force for this request (writer thread: the client
    profile's floor comes from the trace, P12) and content storage resolved tighten-only over every level (Rust)."""
    from context_compiler import _core, privacy_mode
    mode = privacy_mode.current_mode(workspace, client_floor=privacy_mode.client_floor_of(trace))
    storage = _core.protection_resolve("content_storage", content_storage_levels(trace, workspace))[0]
    return _core.workflow_capture_resolve(level, capture_above(), mode, storage)


def complete(trace: Any) -> bool:
    """False when the proxy saw the response stream error, time out or the client disconnect (the relay's
    `timing_flags`). A stream that ends cleanly without its terminal event is not detected here."""
    flags = getattr(trace, "timing_flags", None) or {}
    return not (flags.get("interrupted") or flags.get("client_gone") or flags.get("upstream_timeout"))


def write(trace: Any, pool: Any) -> Optional[dict]:
    """Writer thread: write this run's capture. Returns what was written (tests, the trace) or None."""
    item = getattr(trace, "workflow_capture", None)
    if not item or pool is None:
        release(trace)
        return None
    release(trace)  # drop the body reference and give back its budget as soon as it is read
    family, raw, level, skipped, _ = item
    workspace = _workspace(trace)
    if skipped:
        from context_compiler import workflow_store
        with pool.connection() as conn:
            with conn.transaction():
                workflow_store.Store(conn, workspace).capture_notice(skipped)
        return {"capture": "skipped", "reason": skipped}
    mode, refusal = effective_mode(trace, level, workspace)
    if mode == "off":
        return {"capture": "skipped", "reason": "off"}
    body = json.loads(raw)
    if not isinstance(body, dict):
        return {"capture": "skipped", "reason": "unparsed"}
    from context_compiler import workflow_store
    cfg = retention()
    with pool.connection() as conn:
        with conn.transaction():
            out = workflow_store.Store(conn, workspace).capture(
                workflow_id(workspace, _agent(trace)), family, body, mode,
                run_id=getattr(trace, "run_id", None), request_id=str(trace.request_id)[:64], refused=refusal,
                request_bytes=len(raw), response_bytes=int(getattr(trace, "workflow_response_bytes", 0) or 0),
                complete=complete(trace), **cfg)
    return out
