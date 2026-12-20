"""C3 v3 projects (spec 2026-10-20 section 6): team and personal projects inside a workspace, and which project and
conversation a run belongs to. Owns the `-- C3 v3 scopes` tables of catalog_store.CATALOG_SCHEMA_SQL. Decisions are in
Rust (catalog.prj_enter / prj_decide); this module only reads and writes rows."""
from __future__ import annotations

import hashlib
import re
import secrets
from typing import Any, Optional

from context_compiler.catalog_store import _bump

CONVERSATION_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def _new_id() -> str:
    return "prj_" + secrets.token_hex(8)


def _bound(conn: Any, workspace: str, catalog: str) -> bool:
    return conn.execute("SELECT 1 FROM cc_workspace_bindings WHERE workspace_id = %s AND catalog_id = %s",
                        (workspace, catalog)).fetchone() is not None


def _personal_name(principal: str) -> str:
    """The personal project's name: the principal id, shortened with a hash suffix when it exceeds 128 characters so two
    long principals sharing a prefix cannot collide on UNIQUE (workspace_id, kind, name)."""
    if len(principal) <= 128:
        return principal
    return principal[:119] + "_" + hashlib.sha256(principal.encode()).hexdigest()[:8]


def create_project(conn: Any, workspace: str, name: str, members: list, catalogs: list, actor: str) -> str:
    """A team project with these members and catalogs (each bound to the workspace)."""
    for cat in catalogs:
        if not _bound(conn, workspace, cat):
            raise ValueError("catalog_not_bound")
    pid = _new_id()
    row = conn.execute("""INSERT INTO cc_projects (project_id, workspace_id, name, kind, created_by)
                          VALUES (%s, %s, %s, 'team', %s)
                          ON CONFLICT (workspace_id, kind, name) DO NOTHING RETURNING project_id""",
                       (pid, workspace, name, actor)).fetchone()
    if row is None:
        raise ValueError("name_taken")
    for m in members:
        set_member(conn, pid, m, actor, bump=False)
    for cat in catalogs:
        conn.execute("INSERT INTO cc_project_bindings (project_id, catalog_id, bound_by) VALUES (%s, %s, %s)",
                     (pid, cat, actor))
    _bump(conn)
    return pid


def personal_project(conn: Any, workspace: str, principal: str) -> str:
    """The principal's personal project in this workspace, created on first use (safe under concurrent first use)."""
    found = conn.execute("SELECT project_id FROM cc_projects WHERE workspace_id = %s AND owner_id = %s",
                         (workspace, principal)).fetchone()
    if found:
        return found[0]
    created = conn.execute("""INSERT INTO cc_projects (project_id, workspace_id, name, kind, owner_id, created_by)
                              VALUES (%s, %s, %s, 'personal', %s, 'system')
                              ON CONFLICT DO NOTHING RETURNING project_id""",
                           (_new_id(), workspace, _personal_name(principal), principal)).fetchone()
    if created:
        _bump(conn)
        return created[0]
    # a concurrent first use hit the owner key or the (workspace, kind, name) key: either way the winner's row exists
    found = conn.execute("SELECT project_id FROM cc_projects WHERE workspace_id = %s AND owner_id = %s",
                         (workspace, principal)).fetchone()
    if found is None:
        raise ValueError("personal_project_unavailable")
    return found[0]


def set_member(conn: Any, project: str, principal: str, actor: str, bump: bool = True) -> None:
    conn.execute("""INSERT INTO cc_project_members (project_id, principal_id, added_by) VALUES (%s, %s, %s)
                    ON CONFLICT (project_id, principal_id) DO NOTHING""", (project, principal, actor))
    if bump:
        _bump(conn)


def remove_member(conn: Any, project: str, principal: str) -> None:
    conn.execute("DELETE FROM cc_project_members WHERE project_id = %s AND principal_id = %s", (project, principal))
    _bump(conn)


def set_binding(conn: Any, project: str, catalog: str, actor: str) -> None:
    ws = conn.execute("SELECT workspace_id FROM cc_projects WHERE project_id = %s AND kind = 'team'",
                      (project,)).fetchone()
    if ws is None:
        raise ValueError("project_not_found")
    if not _bound(conn, ws[0], catalog):
        raise ValueError("catalog_not_bound")
    conn.execute("""INSERT INTO cc_project_bindings (project_id, catalog_id, bound_by) VALUES (%s, %s, %s)
                    ON CONFLICT (project_id, catalog_id) DO NOTHING""", (project, catalog, actor))
    _bump(conn)


def remove_binding(conn: Any, project: str, catalog: str) -> None:
    conn.execute("DELETE FROM cc_project_bindings WHERE project_id = %s AND catalog_id = %s", (project, catalog))
    _bump(conn)


def unbind_catalog_everywhere(conn: Any, workspace: str, catalog: str) -> None:
    """Called by workspace_store.remove_binding in the same transaction, so the snapshot keeps building."""
    conn.execute("""DELETE FROM cc_project_bindings b USING cc_projects p
                    WHERE b.project_id = p.project_id AND p.workspace_id = %s AND b.catalog_id = %s""",
                 (workspace, catalog))


def archive(conn: Any, project: str, actor: str) -> None:
    conn.execute("UPDATE cc_projects SET status = 'archived' WHERE project_id = %s", (project,))
    _bump(conn)


def read_projects(conn: Any) -> list:
    """Every project in the Rust `Project` shape (snapshot input)."""
    members: dict = {}
    for pid, who in conn.execute("SELECT project_id, principal_id FROM cc_project_members ORDER BY 1, 2").fetchall():
        members.setdefault(pid, []).append(who)
    cats: dict = {}
    for pid, cat in conn.execute("SELECT project_id, catalog_id FROM cc_project_bindings ORDER BY 1, 2").fetchall():
        cats.setdefault(pid, []).append(cat)
    out = []
    for pid, wid, name, kind, owner, status in conn.execute(
            "SELECT project_id, workspace_id, name, kind, owner_id, status FROM cc_projects ORDER BY project_id"):
        out.append({"id": pid, "workspace": wid, "name": name, "kind": kind, "owner": owner, "status": status,
                    "members": members.get(pid, []) if kind == "team" else [],
                    "catalogs": cats.get(pid, []) if kind == "team" else []})
    return out


def project_summary(conn: Any, project: str) -> Optional[dict]:
    """One project with its members, catalogs and run count, or None."""
    for p in read_projects(conn):
        if p["id"] == project:
            p["runs"] = conn.execute("SELECT COUNT(*) FROM cc_run_projects WHERE project_id = %s",
                                     (project,)).fetchone()[0]
            return p
    return None


def attribute_run(conn: Any, row: dict) -> None:
    """The run's project and conversation, first writer wins (ids only)."""
    conv = row.get("conversation") or ""
    if conv and not CONVERSATION_RE.fullmatch(conv):
        conv = ""
    conn.execute("""INSERT INTO cc_run_projects (run_id, project_id, conversation_id) VALUES (%s::uuid, %s, %s)
                    ON CONFLICT (run_id) DO NOTHING""", (row["run_id"], row["project"], conv))
