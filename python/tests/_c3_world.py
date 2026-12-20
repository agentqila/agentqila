"""The shared-mode world the C3 Postgres tests share: a scratch database (never ccdb) with catalogs Finance and Support,
one namespace each, 3 synthetic runs per namespace, 2 unassigned runs and a subagent of a Finance run; users `fin`
(operator, content on Finance), `sup` (viewer, read on Support), `aud` (viewer, browse on the organization) and
`admin`; and the dashboard app in shared mode on that database."""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from _scratch_pg import scratch_dsn
from context_compiler import catalog_store as store
from context_compiler.dashboard import server
from context_compiler.dashboard.auth import Role
from _dash import auth, make_user, remote_client


def _run(conn, parent=None):
    rid = str(uuid.uuid4())
    conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, title, cost_usd) VALUES (%s, %s, %s, 1.0)",
                 (rid, parent, f"synthetic {rid[:8]}"))
    return rid


@pytest.fixture
def world(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_scope") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            fin_cat = store.create_catalog(conn, "Finance", "setup")
            sup_cat = store.create_catalog(conn, "Support", "setup")
            fin_ns = store.create_namespace(conn, fin_cat, "Payroll", "setup")
            sup_ns = store.create_namespace(conn, sup_cat, "Tier 1", "setup")
            fin_runs = [_run(conn) for _ in range(3)]
            sup_runs = [_run(conn) for _ in range(3)]
            legacy = [_run(conn) for _ in range(2)]
            child = _run(conn, parent=fin_runs[0])
            store.assign_runs(conn, fin_ns, fin_runs, "setup")
            store.assign_runs(conn, sup_ns, sup_runs, "setup")
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        users_roles = {"fin": Role.OPERATOR, "sup": Role.VIEWER, "aud": Role.VIEWER, "admin": Role.ADMIN}
        users = {name: make_user(app, role) for name, role in users_roles.items()}
        with psycopg.connect(dsn) as conn:
            # users created after create_app are mirrored but not members of ws_default (R2): add them, so each sees
            # in the Default workspace what R1 showed
            from context_compiler import workspace_store
            workspace_store.mirror_users(conn, [(u.name, role, True) for u, role in
                                                ((users[n], users_roles[n]) for n in users)], complete=False)
            for u in users.values():
                workspace_store.set_member(conn, "ws_default", u.name, "user", "setup")
            store.set_grant(conn, users["fin"].name, fin_cat, "content", "setup")
            store.set_grant(conn, users["sup"].name, sup_cat, "read", "setup")
            store.set_grant(conn, users["aud"].name, "org_default", "browse", "setup")
            conn.commit()
        yield SimpleNamespace(app=app, dsn=dsn, users=users, fin_ns=fin_ns, sup_ns=sup_ns, fin_cat=fin_cat,
                              fin=fin_runs, sup=sup_runs, legacy=legacy, child=child)


def _get(w, who, path, **headers):
    return remote_client(w.app).get(path, headers={**auth(w.users[who].token), **headers})


def _listed(w, who, **headers):
    r = _get(w, who, "/api/runs", **headers)
    assert r.status_code == 200, r.text
    return {x["run_id"] for x in r.json()["runs"]}
