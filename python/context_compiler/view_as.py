"""View as (spec docs/superpowers/specs/2026-11-23-view-granularity-audit.md, section 9): an org admin looks at the
dashboard as a department admin, a workspace admin or a plain member would, read-only, for a short while.

What the previewed role sees is decided in Rust (`cc-policy` `view_scopes::view_as`): it takes the admin's real facts and a
target role and returns the facts that role would have; the ordinary resolver then runs on those, so the preview shows
exactly what the role would see and never more than the admin holds. This module only keeps the session (so the header is
validated against the signed-in person on every request, never trusted), writes it down and ends it.

The session is a row of `cc_view_as_sessions`: who started it, the target role, and when it ends (30 minutes). A request
carries `X-CC-View-As: <session id>`; it counts only for the person who started it, before it ends or expires.
"""
from __future__ import annotations

import json
import secrets
from typing import Any, Optional

HEADER = "x-cc-view-as"
TTL_SECONDS = 30 * 60
KINDS = ("org", "department", "workspace_admin", "member")
READ_METHODS = ("GET", "HEAD", "OPTIONS")

SCHEMA = """
CREATE TABLE IF NOT EXISTS cc_view_as_sessions (
 session_id VARCHAR(64) PRIMARY KEY,
 actor VARCHAR(255) NOT NULL,
 target JSONB NOT NULL,
 label TEXT NOT NULL DEFAULT '',
 started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 expires_at TIMESTAMPTZ NOT NULL,
 ended_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS cc_view_as_actor ON cc_view_as_sessions(actor);
"""


class ViewAsDenied(Exception):
    """The Rust rules (or this module) refused the preview; `code` is the machine reason."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def ensure_schema(conn: Any) -> None:
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    conn.execute(SCHEMA)


def substitute(real_facts: dict, target: dict) -> dict:
    """`{"facts", "label", "target"}` for the role, from the Rust core; raises ViewAsDenied with the core's reason."""
    from context_compiler import _core
    try:
        out = json.loads(_core.view_scopes_view_as_json(json.dumps({"facts": real_facts, "target": target})))
    except Exception as e:  # noqa: BLE001 - an old core or a bad answer is a denial
        raise ViewAsDenied("engine_unavailable") from e
    if not isinstance(out, dict) or not out.get("ok"):
        raise ViewAsDenied(str((out or {}).get("denied") or "engine_unavailable"))
    return out


def clean_target(raw: Any) -> dict:
    """The target as the core takes it; a bad shape is a denial (ids are short identifiers, never free text)."""
    if not isinstance(raw, dict) or raw.get("kind") not in KINDS:
        raise ViewAsDenied("unknown_target")
    out = {"kind": raw["kind"]}
    for k in ("department", "workspace"):
        v = str(raw.get(k) or "").strip()[:64]
        out[k] = v
    return out


def start(conn: Any, actor: str, target: dict, label: str, ttl: int = TTL_SECONDS) -> dict:
    ensure_schema(conn)
    sid = "va_" + secrets.token_urlsafe(24)
    row = conn.execute(
        "INSERT INTO cc_view_as_sessions (session_id, actor, target, label, expires_at) "
        "VALUES (%s, %s, %s::jsonb, %s, NOW() + make_interval(secs => %s)) RETURNING expires_at",
        (sid, actor[:255], json.dumps(target), label[:200], ttl)).fetchone()
    conn.commit()
    return {"session": sid, "label": label, "target": target, "expires_at": row[0].isoformat(), "ttl_seconds": ttl}


def active(conn: Any, session_id: str, actor: str) -> Optional[dict]:
    """The session when it belongs to `actor`, has not ended and has not expired; else None."""
    import psycopg
    if not session_id or len(session_id) > 64:
        return None
    try:
        r = conn.execute(
            "SELECT target, label, expires_at FROM cc_view_as_sessions "
            "WHERE session_id = %s AND actor = %s AND ended_at IS NULL AND expires_at > NOW()", (session_id, actor)).fetchone()
        conn.rollback()
    except psycopg.errors.UndefinedTable:
        conn.rollback()
        return None
    if r is None:
        return None
    return {"session": session_id, "target": r[0], "label": r[1], "expires_at": r[2].isoformat()}


def stop(conn: Any, session_id: str, actor: str) -> Optional[dict]:
    """End the session (idempotent); the session's description when this call ended it, else None."""
    import psycopg
    try:
        r = conn.execute(
            "UPDATE cc_view_as_sessions SET ended_at = NOW() WHERE session_id = %s AND actor = %s AND ended_at IS NULL "
            "RETURNING target, label", (session_id, actor)).fetchone()
        conn.commit()
    except psycopg.errors.UndefinedTable:
        conn.rollback()
        return None
    return None if r is None else {"session": session_id, "target": r[0], "label": r[1]}


def expire_if_due(conn: Any, session_id: str, actor: str) -> Optional[dict]:
    """Mark a session whose time is up as ended and return its description (so the caller writes `view_as_expire` once);
    None when there is nothing to end (unknown, someone else's, already ended, still running)."""
    import psycopg
    try:
        r = conn.execute(
            "UPDATE cc_view_as_sessions SET ended_at = NOW() WHERE session_id = %s AND actor = %s AND ended_at IS NULL "
            "AND expires_at <= NOW() RETURNING target, label", (session_id, actor)).fetchone()
        conn.commit()
    except psycopg.errors.UndefinedTable:
        conn.rollback()
        return None
    return None if r is None else {"session": session_id, "target": r[0], "label": r[1]}


def audit_detail(op: str, target: dict, label: str, session_id: str = "") -> str:
    return f"op={op} role={target.get('kind')} department={target.get('department') or '-'} " \
           f"workspace={target.get('workspace') or '-'} label={label[:80]!r} session={session_id[-8:] or '-'}"
