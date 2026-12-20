"""Accountable owners of service accounts and agents: gather facts, call Rust, store the answer.

Who may be named, the wording of the "Role / owner" chip, the free-text backfill and the unowned count are decided by the
Rust core (`cc-policy` `ownership`, through `_core.ownership_json`). This module only reads the principal rows those
decisions need. A refusal is `WorkspaceWriteError` with Rust's fixed code (`invalid_owner_*`), which the routes answer
as a 400.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from context_compiler import _core
from context_compiler.workspace_store import WorkspaceWriteError


def _ask(which: str, value: dict) -> dict:
    return json.loads(_core.ownership_json(which, json.dumps(value)))


def check(conn: Any, subject_kind: str, owner_id: Optional[str]) -> Optional[str]:
    """The owner person to record for a `subject_kind` (None clears it). Raises WorkspaceWriteError when Rust refuses."""
    owner_id = (owner_id or "").strip() if isinstance(owner_id, str) or owner_id is None else "\x00"
    row = conn.execute("SELECT kind, status FROM cc_principals WHERE principal_id = %s", (owner_id,)).fetchone() if owner_id else None
    out = _ask("assign", {"subject_kind": subject_kind, "owner_id": owner_id,
                          "owner": {"exists": row is not None, "kind": row[0] if row else "", "status": row[1] if row else ""}})
    if not out.get("ok"):
        raise WorkspaceWriteError(out.get("error", "invalid_owner_unknown"))
    return out["owner_principal_id"]


def names(conn: Any, ids: list) -> dict:
    ids = sorted({i for i in ids if i})
    if not ids:
        return {}
    return dict(conn.execute("SELECT principal_id, display_name FROM cc_principals WHERE principal_id = ANY(%s)", (ids,)).fetchall())


def chip(subject_kind: str, owner_id: Optional[str], owner_name: str = "", free_text: str = "") -> dict:
    """`{role, state, label, owner_principal_id}` for one row (Rust's wording)."""
    return _ask("chip", {"subject_kind": subject_kind, "owner_id": owner_id or "", "owner_name": owner_name or "",
                         "free_text": free_text or ""})


def unowned(agents: list) -> dict:
    """`{total, unowned}`: how many of the rows (each with `owner_principal_id`) name no owner person."""
    return _ask("summary", {"agents": [{"owner_principal_id": a.get("owner_principal_id")} for a in agents]})


def backfill(rows: list, principals: list) -> dict:
    """`{assignments, left}`: free-text owners that equal exactly one active user."""
    return _ask("backfill", {"rows": rows, "principals": principals})
