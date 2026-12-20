"""GET /api/account/dataplane (C3 R3 SO14, SO27, Task 11) on a scratch Postgres database (never ccdb), shared mode:
org admins only and closed (403) to every other role; replicas come from cc_dataplane_replicas joined with
cc_dataplane_replica_state; liveness is the heartbeat within scale.LIVE_S; a live replica whose key fingerprints differ
from the oldest live replica's names the keys; the answer holds ids, versions, fingerprints and numbers only."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import scale  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ACCOUNT, ROUTE_SCOPES  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

ROUTE = ("GET", "/api/account/dataplane")


@pytest.fixture
def w(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_dpapi") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        users = {n: make_user(app, r) for n, r in {"admin": Role.ADMIN, "op": Role.OPERATOR, "viewer": Role.VIEWER}.items()}
        yield SimpleNamespace(app=app, dsn=dsn, users=users, c=remote_client(app))


def _seed(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        conn.execute("""INSERT INTO cc_dataplane_replicas (replica_id, kind, started_at, heartbeat_at, auth_epoch)
                        VALUES ('px_old', 'proxy', NOW() - interval '2 hours', NOW(), 3),
                               ('px_new', 'proxy', NOW() - interval '1 hour', NOW() - interval '1 second', 3),
                               ('px_dead', 'proxy', NOW() - interval '3 hours', NOW() - interval '1 hour', 2),
                               ('px_gone', 'proxy', NOW() - interval '9 days', NOW() - interval '8 days', 1)""")
        conn.execute("""INSERT INTO cc_dataplane_replica_state (replica_id, kind, snapshot_versions, last_sync_at,
                            sync_lag_ms, sync_errors, key_fps, ready)
                        VALUES ('px_old', 'proxy', '{"catalog": 7, "rules": 2}', NOW(), 12, 0,
                                '{"checkpoint": "aaaaaaaa", "single_use": "bbbbbbbb"}', TRUE),
                               ('px_new', 'proxy', '{"catalog": 7}', NOW() - interval '2 seconds', 30, 4,
                                '{"checkpoint": "aaaaaaaa", "single_use": "cccccccc"}', FALSE)""")
        conn.commit()


def _get(w, who):
    return w.c.get(ROUTE[1], headers=auth(w.users[who].token))


def test_route_is_in_both_tables_as_an_account_route(w):
    assert ROUTE_SCOPES[ROUTE] == ACCOUNT and ROUTE in ROUTE_PERMISSIONS


@pytest.mark.parametrize("who", ["op", "viewer"])
def test_everyone_but_an_org_admin_is_refused(w, who):
    _seed(w.dsn)
    r = _get(w, who)
    assert r.status_code == 403 and "replicas" not in r.text


def test_no_credentials_is_refused(w):
    assert w.c.get(ROUTE[1]).status_code in (401, 403)


def test_admin_sees_live_and_dead_replicas_with_state_and_key_mismatch(w):
    _seed(w.dsn)
    r = _get(w, "admin")
    assert r.status_code == 200, r.text
    body = r.json()
    by = {x["replica_id"]: x for x in body["replicas"]}
    assert set(by) == {"px_old", "px_new", "px_dead"}  # a replica silent for more than a day is not listed
    assert [x["replica_id"] for x in body["replicas"]] == ["px_dead", "px_old", "px_new"]  # oldest start first
    assert body["live_replicas"] == 2 and body["live_s"] == scale.LIVE_S
    assert by["px_old"]["live"] and by["px_new"]["live"] and not by["px_dead"]["live"]
    assert by["px_old"]["ready"] is True and by["px_new"]["ready"] is False
    assert by["px_old"]["snapshot_versions"] == {"catalog": 7, "rules": 2}
    assert (by["px_new"]["sync_lag_ms"], by["px_new"]["sync_errors"]) == (30, 4)
    assert by["px_old"]["key_mismatch"] == []  # the oldest live replica is the reference
    assert by["px_new"]["key_mismatch"] == ["single_use"]
    assert by["px_dead"]["key_mismatch"] == [] and by["px_dead"]["last_sync_at"] is None
    assert by["px_old"]["key_fps"]["checkpoint"] == "aaaaaaaa"


def test_empty_data_plane_is_an_empty_list(w):
    r = _get(w, "admin")
    assert r.status_code == 200 and r.json()["replicas"] == [] and r.json()["live_replicas"] == 0


def test_answer_holds_no_secret_shaped_field(w):
    _seed(w.dsn)
    text = json.dumps(_get(w, "admin").json())
    for banned in ("token", "secret", "password", "dsn", "nonce"):
        assert banned not in text.lower()


def _workspace_people(w):
    """A workspace admin and a workspace member (operator role, neither an org admin), with their workspace."""
    import psycopg
    from context_compiler import workspace_store as ws
    people = {n: make_user(w.app, Role.OPERATOR) for n in ("ws_admin", "ws_member")}
    with psycopg.connect(w.dsn) as conn:
        ws.mirror_users(conn, [(p.name, "operator", True) for p in people.values()], complete=False)
        wid = ws.create_workspace(conn, "Data plane team", "", [], None, [people["ws_member"].name],
                                  [people["ws_admin"].name], False, "test")
        conn.commit()
    return people, wid


@pytest.mark.parametrize("who", ["ws_admin", "ws_member"])
def test_a_workspace_admin_or_member_is_refused_before_any_system_read(w, monkeypatch, who):
    """Task 13 carry: the route reads platform tables through the dashboard's system connection
    (rls.SYSTEM_CONNECTION_CALLERS), so its admin gate must hold for every non-admin, workspace admins included,
    with or without a workspace header, and the system read (query_dataplane) must never run for them."""
    _seed(w.dsn)
    people, wid = _workspace_people(w)
    opened = []
    real = server._DashboardDB.query_dataplane

    def spy(self):
        opened.append(1)
        return real(self)
    monkeypatch.setattr(server._DashboardDB, "query_dataplane", spy)
    for headers in ({}, {"X-CC-Workspace": wid}):
        r = w.c.get(ROUTE[1], headers={**auth(people[who].token), **headers})
        assert r.status_code == 403 and "replicas" not in r.text and "px_old" not in r.text
    assert opened == []
    assert _get(w, "admin").status_code == 200 and opened  # the spy is live: an org admin's read opens it
