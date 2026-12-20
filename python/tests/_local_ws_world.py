"""A local-mode dashboard (loopback, local accounts) on a scratch Postgres (never ccdb) for the local-workspace tests.

`make_world(dsn, flag)` starts the app the way a restart does: R2 migration, user mirror, and the membership upgrade
when CC_LOCAL_WORKSPACES is not off. Accounts made afterwards with `account()` are mirrored principals (as the Users
page makes them) and members of ws_default only when `member=` says so."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Optional

import psycopg

from _dash import auth, make_user, remote_client
from context_compiler import catalog_store, workspace_store
from context_compiler.dashboard import server
from context_compiler.dashboard.auth import Role


def prepare(dsn: str) -> None:
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as conn:
        conn.execute(SCHEMA_SQL)
        catalog_store.ensure_schema(conn)
        conn.commit()


def make_app(monkeypatch, dsn: str, flag: Optional[str] = None):
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    if flag is None:
        monkeypatch.delenv("CC_LOCAL_WORKSPACES", raising=False)
    else:
        monkeypatch.setenv("CC_LOCAL_WORKSPACES", flag)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return server.create_app(dsn)


def account(app, dsn: str, role: str, member: Optional[str] = None):
    """A new dashboard account of `role`, mirrored as a principal; `member` is its ws_role in ws_default (None: none)."""
    u = make_user(app, role, enrol=False)  # the test decides who is a member of what
    with psycopg.connect(dsn) as conn:
        workspace_store.mirror_users(conn, [(u.name, role, True)], complete=False)
        if member:
            workspace_store.set_member(conn, "ws_default", u.name, member, "setup")
        conn.commit()
    return u


def make_world(monkeypatch, dsn: str, flag: Optional[str] = None):
    prepare(dsn)
    app = make_app(monkeypatch, dsn, flag)
    admin = account(app, dsn, Role.ADMIN, member="operator")  # like the live DB: an admin who is only `operator`
    return SimpleNamespace(app=app, dsn=dsn, admin=admin, client=remote_client(app), h=lambda u, **k: {**auth(u.token), **k})


def sql(dsn: str, query: str, args: tuple = ()):
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(query, args).fetchall() if query.lstrip().upper().startswith("SELECT") else conn.execute(query, args) and []
        conn.commit()
    return rows
