"""Account console connector API, the background sync runner and the refusal of hand edits on connector-owned
catalogs (C3 R3 Databricks mirror, Task 4) on a scratch Postgres database. Org admins only; local mode answers 404.
The client secret is a reference: its value is never accepted, returned, audited or logged."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from types import SimpleNamespace  # noqa: E402

from fake_databricks import FakeDatabricks  # noqa: E402
from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import connector_api as api_mod  # noqa: E402
from context_compiler import connector_store as cn  # noqa: E402
from context_compiler import connector_sync as sync_mod  # noqa: E402
from context_compiler import workspace_store as ws  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.scope import ACCOUNT, ROUTE_SCOPES  # noqa: E402
from _dash import auth, local_client, make_user, remote_client  # noqa: E402

BASE = "/api/account/connectors"
HOST = "https://adb-1.azuredatabricks.net"
SECRET = "s3cr3t-Value-ZQX-7731"
NEW = {"name": "Lakehouse", "host": HOST, "client_id": "client-1", "client_secret_ref": "env:CC_DBX_LAKE"}


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("CC_DBX_LAKE", SECRET)
    sync_mod.clear_token_cache()
    yield
    sync_mod.clear_token_cache()


@pytest.fixture
def s(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_connapi") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        admin, viewer = make_user(app, "admin"), make_user(app, "viewer")
        with psycopg.connect(dsn) as c:
            ws.mirror_users(c, [(admin.name, "admin", True), (viewer.name, "viewer", True)], complete=False)
            c.commit()
        yield SimpleNamespace(app=app, dsn=dsn, admin=admin, viewer=viewer, c=remote_client(app), h=auth(admin.token))


def q(dsn, sql, params=()):
    import psycopg
    with psycopg.connect(dsn) as c:
        cur = c.execute(sql, params)
        rows = cur.fetchall() if cur.description else None
        c.commit()
        return rows


def create(s, **over) -> str:
    r = s.c.post(BASE, json={**NEW, **over}, headers=s.h)
    assert r.status_code == 200, r.text
    return r.json()["connector"]["connector_id"]


def world(dsn):
    """A AQ principal matched to a Databricks user, and a small Unity Catalog: the fake Databricks."""
    q(dsn, """INSERT INTO cc_principals (principal_id, kind, source, external_id, status)
              VALUES ('p-alice', 'user', 'entra', 'oid-alice', 'active')""")
    fake = FakeDatabricks(HOST, "client-1", SECRET, page_size=2)
    fake.add_user("alice@x.com", "oid-alice")
    fake.add_user("carol@x.com", "oid-carol")
    fake.add("catalog", "main")
    fake.add("schema", "main.sales")
    fake.add("table", "main.sales.orders")
    fake.add("function", "main.sales.score")
    fake.grant("catalog", "main", "alice@x.com", "USE CATALOG", "USE SCHEMA")
    fake.grant("table", "main.sales.orders", "alice@x.com", "SELECT")
    fake.grant("table", "main.sales.orders", "carol@x.com", "SELECT")
    return fake


def synced(s, monkeypatch) -> SimpleNamespace:
    """A connector synced once from the fake: its id, catalog, the schema namespace and the mirrored assets."""
    fake = world(s.dsn)
    monkeypatch.setattr(sync_mod, "urllib_http", fake)
    cid = create(s)
    r = s.c.post(f"{BASE}/{cid}/sync", headers=s.h)
    assert r.status_code == 200 and r.json()["outcome"] == "ok", r.text
    nodes = dict(q(s.dsn, "SELECT source_full_name, node_id FROM cc_connector_nodes WHERE connector_id = %s", (cid,)))
    return SimpleNamespace(cid=cid, cat=cn.catalog_id_for(cid), ns=nodes["main.sales"],
                           table=nodes["main.sales.orders"], fn=nodes["main.sales.score"], fake=fake)


ALL = [("GET", "", None), ("POST", "", NEW), ("GET", "/dbx_0123456789ab", None),
       ("PATCH", "/dbx_0123456789ab", {"enabled": False}), ("DELETE", "/dbx_0123456789ab", None),
       ("POST", "/dbx_0123456789ab/sync", None), ("GET", "/dbx_0123456789ab/runs", None),
       ("GET", "/dbx_0123456789ab/unmatched", None)]
PATTERNS = {"": "", "/dbx_0123456789ab": "/{connector_id}", "/dbx_0123456789ab/sync": "/{connector_id}/sync",
            "/dbx_0123456789ab/runs": "/{connector_id}/runs",
            "/dbx_0123456789ab/unmatched": "/{connector_id}/unmatched"}


# -- routes and tables --

def test_routes_are_served_and_in_both_tables(s):
    from fastapi.routing import APIRoute
    served = {(m, r.path) for r in s.app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}
              if r.path.startswith(BASE)}
    want = {(m, BASE + PATTERNS[p]) for m, p, _ in ALL}
    assert served == want
    for key in want:
        assert ROUTE_SCOPES[key] == ACCOUNT and ROUTE_PERMISSIONS[key] == "config", key


def test_only_org_admins_may(s):
    v = auth(s.viewer.token)
    for m, p, body in ALL:
        assert s.c.request(m, BASE + p, json=body, headers=v).status_code == 403, (m, p)
        assert s.c.request(m, BASE + p, json=body).status_code == 401, (m, p)
    assert q(s.dsn, "SELECT count(*) FROM cc_connectors")[0][0] == 0


def test_local_mode_answers_404_and_starts_no_runner(monkeypatch):
    with scratch_dsn("cc_connapi_local") as dsn:
        monkeypatch.setenv("CC_INSTALL_MODE", "local")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        assert app.state.connector_runner is None
        c = local_client(app)
        h = auth(make_user(app, "admin").token)
        for m, p, body in ALL:
            assert c.request(m, BASE + p, json=body, headers=h).status_code == 404, (m, p)


def test_shared_mode_starts_the_runner_on_startup_and_stops_it_on_shutdown(s):
    runner = s.app.state.connector_runner
    assert runner is not None and not runner.running
    with remote_client(s.app):  # entering runs the startup events, leaving the shutdown events
        assert runner.running
    assert not runner.running


# -- create / read / update / delete --

def test_create_validates_every_input(s):
    bad = [{**NEW, "host": "http://adb-1.azuredatabricks.net"}, {**NEW, "host": "https://u:p@adb-1.net"},
           {**NEW, "host": "https://adb-1.net/path"}, {**NEW, "name": ""}, {**NEW, "name": "x" * 129},
           {**NEW, "name": "bad\nname"}, {**NEW, "client_secret_ref": "env:PATH"},
           {**NEW, "client_secret_ref": SECRET}, {**NEW, "client_secret": SECRET},
           {**NEW, "sync_interval_s": 59}, {**NEW, "sync_interval_s": 86401}, {**NEW, "sync_interval_s": True},
           {**NEW, "sync_interval_s": "300"}, {**NEW, "sync_deadline_s": 59}, {**NEW, "sync_deadline_s": 7201},
           {**NEW, "enabled": "yes"}, {**NEW, "kind": "snowflake"}, {k: v for k, v in NEW.items() if k != "host"}]
    for body in bad:
        r = s.c.post(BASE, json=body, headers=s.h)
        assert r.status_code == 400, (body, r.text)
        assert SECRET not in r.text
    assert q(s.dsn, "SELECT count(*) FROM cc_connectors")[0][0] == 0
    assert q(s.dsn, "SELECT count(*) FROM cc_catalogs WHERE catalog_id LIKE 'cat_src_%%'")[0][0] == 0


def test_create_read_list_never_show_the_secret_value(s, caplog):
    caplog.set_level(logging.DEBUG)
    r = s.c.post(BASE, json={**NEW, "sync_interval_s": 600, "sync_deadline_s": 900, "enabled": False}, headers=s.h)
    assert r.status_code == 200, r.text
    row = r.json()["connector"]
    cid = row["connector_id"]
    assert row["client_secret_ref"] == "env:CC_DBX_LAKE" and row["sync_interval_s"] == 600
    assert row["sync_deadline_s"] == 900 and row["enabled"] is False and row["status"] == "never"
    assert row["catalog_id"] == "cat_src_" + cid and row["syncing"] is False and row["next_sync_at"] is None
    texts = [r.text, s.c.get(BASE, headers=s.h).text, s.c.get(f"{BASE}/{cid}", headers=s.h).text]
    assert [c["connector_id"] for c in s.c.get(BASE, headers=s.h).json()["connectors"]] == [cid]
    audit = q(s.dsn, "SELECT action, resource_id, detail FROM cc_audit_log WHERE action LIKE 'connector_%%'")
    assert [a[:2] for a in audit] == [("connector_create", cid)]
    for t in texts + [str(audit), caplog.text]:
        assert SECRET not in t
    assert s.c.post(BASE, json=NEW, headers=s.h).status_code == 400  # one name, one connector


def test_get_patch_delete(s):
    cid = create(s)
    assert s.c.get(f"{BASE}/dbx_000000000000", headers=s.h).status_code == 404
    assert s.c.get(f"{BASE}/not-an-id", headers=s.h).status_code == 404
    r = s.c.patch(f"{BASE}/{cid}", json={"name": "Lake 2", "sync_interval_s": 120, "enabled": False}, headers=s.h)
    assert r.status_code == 200, r.text
    row = r.json()["connector"]
    assert (row["name"], row["sync_interval_s"], row["enabled"]) == ("Lake 2", 120, False)
    assert q(s.dsn, "SELECT name FROM cc_catalogs WHERE catalog_id = %s", (row["catalog_id"],)) == [("Lake 2",)]
    for bad in ({}, {"sync_interval_s": 30}, {"sync_deadline_s": 8000}, {"host": "http://x"}, {"client_secret": "v"},
                {"status": "ok"}, {"catalog_id": "cat_default"}, {"client_secret_ref": "file:/etc/passwd"}):
        assert s.c.patch(f"{BASE}/{cid}", json=bad, headers=s.h).status_code == 400, bad
    assert s.c.patch(f"{BASE}/dbx_000000000000", json={"enabled": True}, headers=s.h).status_code == 404
    d = s.c.delete(f"{BASE}/{cid}", headers=s.h)
    assert d.status_code == 200 and d.json()["ok"] is True
    assert s.c.get(f"{BASE}/{cid}", headers=s.h).status_code == 404
    assert s.c.delete(f"{BASE}/{cid}", headers=s.h).status_code == 404
    assert q(s.dsn, "SELECT count(*) FROM cc_catalogs WHERE catalog_id = %s", ("cat_src_" + cid,))[0][0] == 0
    actions = [a for (a,) in q(s.dsn, "SELECT action FROM cc_audit_log WHERE action LIKE 'connector_%%' ORDER BY id")]
    assert actions == ["connector_create", "connector_update", "connector_delete"]


def test_writes_are_refused_on_a_read_only_dashboard(s, monkeypatch):
    cid = create(s)
    monkeypatch.setattr(api_mod, "_read_only", lambda db: True)
    for m, p, body in [("POST", "", {**NEW, "name": "Other"}), ("PATCH", f"/{cid}", {"enabled": False}),
                       ("DELETE", f"/{cid}", None), ("POST", f"/{cid}/sync", None)]:
        assert s.c.request(m, BASE + p, json=body, headers=s.h).status_code == 403, (m, p)
    assert q(s.dsn, "SELECT count(*) FROM cc_connectors")[0][0] == 1


# -- sync on demand, runs, unmatched --

def test_manual_sync_records_a_run_and_lists_unmatched(s, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    m = synced(s, monkeypatch)
    row = s.c.get(f"{BASE}/{m.cid}", headers=s.h).json()["connector"]
    assert row["status"] == "ok" and row["last_sync_at"] and row["last_error_code"] is None
    assert row["next_sync_at"] is not None
    runs = s.c.get(f"{BASE}/{m.cid}/runs", headers=s.h).json()["runs"]
    assert len(runs) == 1 and runs[0]["outcome"] == "ok" and runs[0]["nodes_added"] == 3
    un = s.c.get(f"{BASE}/{m.cid}/unmatched", headers=s.h).json()["unmatched"]
    assert [(u["principal"], u["reason"]) for u in un] == [("carol@x.com", "no_cc_principal")]
    assert q(s.dsn, "SELECT 1 FROM cc_audit_log WHERE action = 'connector_sync' AND resource_id = %s", (m.cid,))
    assert s.c.get(f"{BASE}/{m.cid}/runs?limit=0", headers=s.h).status_code == 400
    assert s.c.get(f"{BASE}/dbx_000000000000/runs", headers=s.h).status_code == 404
    assert s.c.get(f"{BASE}/dbx_000000000000/unmatched", headers=s.h).status_code == 404
    assert s.c.post(f"{BASE}/dbx_000000000000/sync", headers=s.h).status_code == 404
    assert SECRET not in caplog.text


def test_a_failed_sync_answers_its_outcome_and_marks_the_connector_stale(s, monkeypatch):
    fake = world(s.dsn)
    fake.fail("/unity-catalog/catalogs", 503)
    monkeypatch.setattr(sync_mod, "urllib_http", fake)
    cid = create(s)
    r = s.c.post(f"{BASE}/{cid}/sync", headers=s.h)
    assert r.status_code == 200 and r.json()["outcome"] == "stale" and r.json()["error_code"]
    row = s.c.get(f"{BASE}/{cid}", headers=s.h).json()["connector"]
    assert row["status"] == "stale" and row["last_error_code"] == r.json()["error_code"]


def test_a_sync_while_another_holds_the_connector_answers_409_busy(s):
    import psycopg
    cid = create(s)
    with psycopg.connect(s.dsn, autocommit=True) as other:
        assert other.execute(sync_mod.TRY_LOCK_SQL, (cid,)).fetchone()[0]
        r = s.c.post(f"{BASE}/{cid}/sync", headers=s.h)
        assert r.status_code == 409 and r.json()["error"] == "busy"


# -- the runner --

def _set_last_run(dsn, cid, at: datetime):
    q(dsn, "INSERT INTO cc_connector_runs (connector_id, started_at, outcome) VALUES (%s, %s, 'ok')", (cid, at))


def test_the_runner_picks_due_enabled_connectors_one_at_a_time(s):
    import psycopg
    a = create(s, name="A", sync_interval_s=300)
    b = create(s, name="B", sync_interval_s=300)
    off = create(s, name="Off", sync_interval_s=60, enabled=False)
    t0 = datetime(2027, 1, 1, tzinfo=timezone.utc)
    _set_last_run(s.dsn, a, t0)
    _set_last_run(s.dsn, off, t0 - timedelta(days=1))
    calls = []

    def fake_sync(db, cid):
        assert runner.current == cid
        calls.append(cid)
        return {"outcome": "ok"}

    runner = api_mod.ConnectorRunner(lambda: s.app.state.connector_runner.get_db(), sync=fake_sync,
                                     jitter=lambda cid, interval: 0.0)
    now = t0.timestamp() + 299
    assert runner.tick(now) == [b]  # b never ran: due at once; a not yet; off is disabled
    assert calls == [b] and runner.current is None
    _set_last_run(s.dsn, b, t0 + timedelta(seconds=299))
    calls.clear()
    assert runner.tick(t0.timestamp() + 300) == [a]
    with psycopg.connect(s.dsn) as c:
        due = api_mod.due_connectors(c, t0.timestamp() + 600, lambda cid, interval: 0.0)
    assert due == [a, b]


def test_the_runner_waits_for_the_jitter_and_retries_a_failed_sync_only_after_the_interval(s):
    cid = create(s, sync_interval_s=600)
    t0 = datetime(2027, 1, 1, tzinfo=timezone.utc)
    q(s.dsn, "INSERT INTO cc_connector_runs (connector_id, started_at, outcome) VALUES (%s, %s, 'stale')", (cid, t0))
    calls = []
    runner = api_mod.ConnectorRunner(s.app.state.connector_runner.get_db, sync=lambda db, c: calls.append(c),
                                     jitter=lambda c, interval: 45.0)
    assert runner.tick(t0.timestamp() + 600) == []
    assert runner.tick(t0.timestamp() + 644) == []
    assert runner.tick(t0.timestamp() + 645) == [cid]
    j = api_mod.default_jitter(cid, 600)
    assert 0 <= j < 30 and j == api_mod.default_jitter(cid, 600)
    assert api_mod.default_jitter(cid, 60) < 6


def test_the_runner_syncs_a_due_connector_against_databricks(s, monkeypatch):
    fake = world(s.dsn)
    monkeypatch.setattr(sync_mod, "urllib_http", fake)
    cid = create(s)
    runner = api_mod.ConnectorRunner(s.app.state.connector_runner.get_db, jitter=lambda c, i: 0.0)
    assert runner.tick(datetime.now(timezone.utc).timestamp()) == [cid]
    assert q(s.dsn, "SELECT status FROM cc_connectors WHERE connector_id = %s", (cid,)) == [("ok",)]
    assert runner.tick(datetime.now(timezone.utc).timestamp()) == []  # just ran: not due


def test_a_runner_failure_never_stops_the_loop(s, caplog):
    caplog.set_level(logging.DEBUG)
    a = create(s, name="A")
    b = create(s, name="B")

    def boom(db, cid):
        if cid == a:
            raise RuntimeError("driver text with " + SECRET)
        return {"outcome": "ok"}

    runner = api_mod.ConnectorRunner(s.app.state.connector_runner.get_db, sync=boom, jitter=lambda c, i: 0.0)
    assert runner.tick(datetime.now(timezone.utc).timestamp()) == [a, b]
    assert "RuntimeError" in caplog.text and SECRET not in caplog.text


def test_a_runner_whose_sync_function_or_clock_fails_keeps_ticking(s, caplog):
    import asyncio
    a = create(s, name="A")
    calls = {"sync_fn": 0, "clock": 0}

    class Flaky(api_mod.ConnectorRunner):
        def sync_fn(self):
            calls["sync_fn"] += 1
            if calls["sync_fn"] == 1:
                raise ImportError("connector_sync could not load")
            return lambda db, cid: {"outcome": "ok"}

    def clock():
        calls["clock"] += 1
        if calls["clock"] == 1:
            raise OSError("no clock")
        return datetime.now(timezone.utc).timestamp()

    runner = Flaky(s.app.state.connector_runner.get_db, clock=clock, jitter=lambda c, i: 0.0)
    assert runner.tick() == []  # the clock failed: nothing attempted, nothing raised
    assert runner.tick() == []  # sync_fn failed
    assert runner.tick() == [a]
    assert "OSError" in caplog.text and "ImportError" in caplog.text

    ticks = []

    class Boom(api_mod.ConnectorRunner):
        def tick(self, now=None):
            ticks.append(now)
            if len(ticks) == 1:
                raise RuntimeError("a tick that raises")
            if len(ticks) >= 3:
                self._stopping.set()
            return []

    asyncio.run(asyncio.wait_for(Boom(lambda: None, tick_s=0.01).run(), 10))
    assert len(ticks) == 3  # the loop outlived the failed tick


def test_a_sync_answer_that_is_not_an_object_is_an_internal_error(s):
    cid = create(s)
    s.app.state.connector_runner._sync = lambda db, c: None
    r = s.c.post(f"{BASE}/{cid}/sync", headers=s.h)
    assert r.status_code == 200 and r.json() == {"outcome": "error", "error_code": "internal"}, r.text


def test_a_disabled_connector_is_not_synced_by_hand(s):
    cid = create(s, enabled=False)
    calls = []
    s.app.state.connector_runner._sync = lambda db, c: calls.append(c)
    r = s.c.post(f"{BASE}/{cid}/sync", headers=s.h)
    assert r.status_code == 409 and r.json()["error"] == "disabled", r.text
    assert calls == []


def test_a_delete_while_a_sync_runs_answers_409_busy(s):
    import psycopg
    cid = create(s)
    with psycopg.connect(s.dsn, autocommit=True) as other:
        assert other.execute(sync_mod.TRY_LOCK_SQL, (cid,)).fetchone()[0]  # what a running sync holds
        r = s.c.delete(f"{BASE}/{cid}", headers=s.h)
        assert r.status_code == 409 and r.json()["error"] == "busy", r.text
        with psycopg.connect(s.dsn) as c:
            with pytest.raises(cn.ConnectorBusy):
                cn.delete_connector(c, cid)
    assert s.c.get(f"{BASE}/{cid}", headers=s.h).status_code == 200
    assert s.c.delete(f"{BASE}/{cid}", headers=s.h).status_code == 200  # the sync ended: the delete goes through


def test_the_list_carries_each_connectors_next_sync(s):
    a, b = create(s, name="A", sync_interval_s=600), create(s, name="B")
    t0 = datetime(2027, 1, 1, tzinfo=timezone.utc)
    _set_last_run(s.dsn, a, t0)
    rows = {r["connector_id"]: r for r in s.c.get(BASE, headers=s.h).json()["connectors"]}
    one = {cid: s.c.get(f"{BASE}/{cid}", headers=s.h).json()["connector"] for cid in (a, b)}
    assert rows == one
    assert rows[b]["next_sync_at"] is None  # never ran: due now
    assert datetime.fromisoformat(rows[a]["next_sync_at"]) >= t0 + timedelta(seconds=600)


# -- hand edits on a connector catalog: 409 connector_owned --

def test_hand_edits_on_a_connector_catalog_are_refused(s, monkeypatch):
    m = synced(s, monkeypatch)
    grants_before = q(s.dsn, "SELECT principal, scope_id, privilege, granted_by FROM cc_catalog_grants ORDER BY 1, 2")
    names_before = q(s.dsn, "SELECT name FROM cc_catalogs WHERE catalog_id = %s", (m.cat,))
    epoch = q(s.dsn, "SELECT epoch FROM cc_auth_meta")[0][0]
    attempts = [
        ("PUT", "/api/admin/catalog/grants", {"principal": s.viewer.name, "scope": m.cat, "privilege": "read"}),
        ("PUT", "/api/admin/catalog/grants", {"principal": s.viewer.name, "scope": m.ns, "privilege": "read"}),
        ("PUT", "/api/admin/catalog/grants", {"principal": s.admin.name, "scope": m.ns, "privilege": "manage"}),
        ("DELETE", f"/api/admin/catalog/grants?principal=p-alice&scope={m.ns}", None),
        ("PUT", f"/api/admin/catalog/nodes/{m.cat}/name", {"name": "Renamed"}),
        ("PUT", f"/api/admin/catalog/nodes/{m.ns}/name", {"name": "renamed"}),
        ("POST", "/api/admin/catalog/namespaces", {"catalog_id": m.cat, "name": "hand"}),
        ("POST", "/api/admin/catalog/assets", {"namespace_id": m.ns, "kind": "dataset", "name": "hand"}),
        ("POST", "/api/admin/catalog/assets", {"namespace_id": m.ns, "kind": "tool", "name": "hand_tool"}),
        ("POST", "/api/account/tools", {"namespace_id": m.ns, "kind": "tool", "name": "hand_tool"}),
        ("DELETE", f"/api/account/tools/{m.fn}", None),
        ("POST", f"/api/admin/catalog/namespaces/{m.ns}/runs", {"run_ids": ["0b6f7c1e-2f4a-4d6e-9a1b-3c5d7e9f1a2b"]}),
        ("PUT", f"/api/admin/catalog/namespaces/{m.ns}/budget", {"monthly_usd": 10}),
    ]
    for method, path, body in attempts:
        r = s.c.request(method, path, json=body, headers=s.h)
        assert r.status_code == 409 and r.json()["error"] == "connector_owned", (method, path, r.status_code, r.text)
    assert q(s.dsn, "SELECT principal, scope_id, privilege, granted_by FROM cc_catalog_grants ORDER BY 1, 2") \
        == grants_before
    assert q(s.dsn, "SELECT name FROM cc_catalogs WHERE catalog_id = %s", (m.cat,)) == names_before
    assert q(s.dsn, "SELECT count(*) FROM cc_namespaces WHERE catalog_id = %s", (m.cat,))[0][0] == 1
    assert q(s.dsn, "SELECT count(*) FROM cc_assets WHERE namespace_id = %s", (m.ns,))[0][0] == 2
    assert q(s.dsn, "SELECT epoch FROM cc_auth_meta")[0][0] == epoch
    assert q(s.dsn, "SELECT count(*) FROM cc_run_namespaces WHERE namespace_id = %s", (m.ns,))[0][0] == 0
    assert q(s.dsn, "SELECT count(*) FROM cc_namespace_budgets WHERE namespace_id = %s", (m.ns,))[0][0] == 0


def test_a_workspace_with_a_runs_grant_on_a_connector_schema_is_refused(s, monkeypatch):
    m = synced(s, monkeypatch)
    r = s.c.post("/api/account/workspaces", json={"name": "Lake WS", "bindings": [{"catalog": m.cat}],
                                                   "runs_schema_id": m.ns, "members": [s.viewer.name],
                                                   "grant_runs_read": True}, headers=s.h)
    assert r.status_code == 409 and r.json()["error"] == "connector_owned", r.text
    assert q(s.dsn, "SELECT count(*) FROM cc_workspaces WHERE name = 'Lake WS'")[0][0] == 0


def test_workspace_bindings_of_a_connector_catalog_stay_manual(s, monkeypatch):
    m = synced(s, monkeypatch)
    r = s.c.post("/api/account/workspaces", json={"name": "Lake WS", "bindings": [{"catalog": m.cat}]}, headers=s.h)
    assert r.status_code == 200, r.text
    wid = r.json()["id"]
    assert s.c.delete(f"/api/account/workspaces/{wid}/bindings/{m.cat}", headers=s.h).status_code == 200
    assert s.c.put(f"/api/account/workspaces/{wid}/bindings/{m.cat}", json={"access": "read_only"},
                   headers=s.h).status_code == 200


def test_the_connector_itself_still_writes_and_edits_are_allowed_after_it_is_deleted(s, monkeypatch):
    import psycopg
    m = synced(s, monkeypatch)
    m.fake.add("schema", "main.ops")
    m.fake.add("table", "main.ops.jobs")
    assert s.c.post(f"{BASE}/{m.cid}/sync", headers=s.h).json()["outcome"] == "ok"  # adds a namespace and an asset
    assert s.c.patch(f"{BASE}/{m.cid}", json={"name": "Lake 2"}, headers=s.h).status_code == 200  # renames its catalog
    with psycopg.connect(s.dsn) as c:
        with pytest.raises(store.ConnectorOwned):
            store.set_grant(c, "p-alice", m.table, "read", "alice")  # an asset of the connector: refused in the store
        c.rollback()
        with pytest.raises(store.ConnectorOwned):
            store.rename(c, m.cat, "x", connector="dbx_000000000000")  # another connector's id does not pass
        c.rollback()
    assert s.c.delete(f"{BASE}/{m.cid}", headers=s.h).status_code == 200
    cat = s.c.post("/api/admin/catalog/catalogs", json={"name": "Hand"}, headers=s.h).json()["id"]
    assert s.c.put("/api/admin/catalog/grants", json={"principal": s.viewer.name, "scope": cat, "privilege": "read"},
                   headers=s.h).status_code == 200


def test_the_explorer_reads_carry_the_mirror_facts_and_a_hand_made_node_has_none(s, monkeypatch):
    m = synced(s, monkeypatch)
    q(s.dsn, "INSERT INTO cc_node_labels (node_id, label, source) VALUES (%s, 'pii', 'databricks')", (m.table,))
    q(s.dsn, "UPDATE cc_connector_nodes SET owner = 'data-eng', comment = 'All orders' WHERE node_id = %s", (m.table,))
    # the explorer shows the catalogs bound to the request's workspace: bind the mirror and one hand-made catalog
    hand = s.c.post("/api/admin/catalog/catalogs", json={"name": "Hand"}, headers=s.h).json()["id"]
    assert s.c.put("/api/admin/catalog/grants", json={"principal": s.admin.name, "scope": "org_default",
                                                      "privilege": "read"}, headers=s.h).status_code == 200
    r = s.c.post("/api/account/workspaces", json={"name": "Lake WS", "bindings": [{"catalog": m.cat}, {"catalog": hand}]},
                 headers=s.h)
    assert r.status_code == 200, r.text
    h = {**s.h, "X-CC-Workspace": r.json()["id"]}
    node = s.c.get(f"/api/catalog/nodes/{m.ns}", headers=h).json()
    assert node["mirror"]["source_full_name"] == "main.sales" and node["mirror"]["source_type"] == "schema"
    row = node["asset_mirrors"][m.table]
    assert row["source_full_name"] == "main.sales.orders" and row["labels"] == ["pii"] and row["mirrored_at"]
    assert set(node["asset_mirrors"]) == {m.table, m.fn}
    cat = s.c.get(f"/api/catalog/nodes/{m.cat}", headers=h).json()["mirror"]
    assert cat["status"] == "ok" and cat["mirrored_at"] and "host" not in cat and "name" not in cat
    asset = s.c.get(f"/api/catalog/assets/{m.table}", headers=h).json()
    assert asset["mirror"]["source_type"] == "table" and asset["mirror"]["labels"] == ["pii"]
    assert (asset["mirror"]["owner"], asset["mirror"]["comment"]) == ("data-eng", "All orders")
    assert (node["mirror"]["owner"], node["mirror"]["comment"]) == ("", "")
    assert (cat["owner"], cat["comment"]) == ("", "")
    assert s.c.get(f"/api/catalog/nodes/{hand}", headers=h).json()["mirror"] is None
