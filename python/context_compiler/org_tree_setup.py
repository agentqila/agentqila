"""Clients and applications of a workspace as tree leaves (the thin, fact-gathering side of `cc-policy` `org_tree`).

A CLIENT is a client profile routed to the workspace (`cc_client_profile_workspaces`: Claude Code, Codex, the embedded SDK and the
others the Connect page supports); its age is the newest run that came in with that client. An APPLICATION is a row of
`cc_applications`. Everything here READS rows, one statement per group; Rust decides who may see them and every status word."""
from __future__ import annotations

from typing import Any

PAGE = 50


def client_children(conn: Any, ws: str, after: int) -> list:
    rows = conn.execute("""SELECT m.client_profile, m.updated_by,
                                  (SELECT EXTRACT(EPOCH FROM NOW() - MAX(r.started_at))::float8 FROM cc_runs r
                                     JOIN cc_run_workspaces rw ON rw.run_id = r.run_id
                                    WHERE rw.workspace_id = m.workspace_id AND r.client = m.client_profile)
                           FROM cc_client_profile_workspaces m WHERE m.workspace_id = %s ORDER BY 1 LIMIT %s OFFSET %s""",
                        (ws, PAGE, max(0, after))).fetchall()
    return [{"id": f"client:{ws}:{c}", "name": c, "kind": "client", "child_count": 0, "age_s": float(age) if age is not None else -1.0,
             "routed_by": by, "detail": "/connect"} for c, by, age in rows]


def application_children(conn: Any, ws: str, after: int) -> list:
    rows = conn.execute("""SELECT application_id, name, environment, client_profile, status FROM cc_applications
                           WHERE workspace_id = %s ORDER BY name, environment LIMIT %s OFFSET %s""", (ws, PAGE, max(0, after))).fetchall()
    return [{"id": f"app:{ws}:{a}", "name": n, "kind": "application", "child_count": 0, "environment": env, "client_profile": prof,
             "app_status": st, "detail": f"/w/{ws}/connect/applications"} for a, n, env, prof, st in rows]


def children(conn: Any, parent: str, after: int) -> tuple:
    """`(items, total)` for `grp:<ws>:clients|applications`, else None."""
    import psycopg
    parts = parent.split(":")
    if len(parts) != 3 or parts[0] != "grp" or parts[2] not in ("clients", "applications"):
        return None
    ws, slug = parts[1], parts[2]
    try:
        if slug == "clients":
            items = client_children(conn, ws, after)
            total = int(conn.execute("SELECT COUNT(*) FROM cc_client_profile_workspaces WHERE workspace_id = %s", (ws,)).fetchone()[0])
        else:
            items = application_children(conn, ws, after)
            total = int(conn.execute("SELECT COUNT(*) FROM cc_applications WHERE workspace_id = %s", (ws,)).fetchone()[0])
    except psycopg.errors.UndefinedTable:
        conn.rollback()
        return [], 0
    return items, max(total, after + len(items))
