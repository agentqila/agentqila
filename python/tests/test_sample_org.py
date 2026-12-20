"""The sample organization ("Acme Corp (sample)"): the CLI (`demo org`, and `demo levels` as its alias) and the admin API, on a scratch
Postgres (never ccdb). Loaded, idempotent, labelled, refused on real data, removed exactly; the rule itself is Rust (`cc_policy::sample_org`)."""
from __future__ import annotations

import argparse

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytest.importorskip("psycopg")
pytest.importorskip("fastapi")

import psycopg  # noqa: E402

from context_compiler import catalog_store as store, demo_levels, sample_org  # noqa: E402


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    for name in ("CC_METRICS_DSN", "CC_PROXY_DSN", "CC_METRICS_DSN_FILE"):
        monkeypatch.delenv(name, raising=False)


def _prepare(dsn):
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        c.commit()


def _n(dsn, sql, args=()):
    with psycopg.connect(dsn) as c:
        return c.execute(sql, args).fetchone()[0]


def _go(dsn, lines, fn=sample_org.run, **kw):
    return fn(argparse.Namespace(dsn=dsn, remove=kw.get("remove", False), force=kw.get("force", False)), lines.append)


def test_dataset_comes_from_the_core():
    d = sample_org.dataset()
    assert d["org_label"] == "Acme Corp (sample)"
    assert [x["name"] for x in d["departments"]] == ["Engineering", "Finance", "Customer Support"]
    assert d["totals"]["workspaces"] == 4 and d["totals"]["runs"] == 20


@requires_postgres
def test_local_install_loads_labelled_idempotent_and_removes_exactly_its_own_rows(monkeypatch):
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    lines: list = []
    with scratch_dsn("cc_test_sample") as dsn:
        _prepare(dsn)
        with psycopg.connect(dsn) as c:  # the user's real traffic in the default workspace
            c.execute("INSERT INTO cc_runs (run_id, title, cost_usd) VALUES (gen_random_uuid(), 'real work', 2)")
            c.commit()
        assert _go(dsn, lines) == 0, lines
        assert _n(dsn, "SELECT COUNT(*) FROM cc_departments WHERE name IN ('Engineering','Finance','Customer Support')") == 3
        assert _n(dsn, "SELECT COUNT(*) FROM cc_workspaces WHERE name IN ('Engineering Platform','Engineering Data Science','Finance Reporting','Support Helpdesk')") == 4
        assert _n(dsn, "SELECT COUNT(*) FROM cc_runs WHERE client = 'sample'") == 20 and _n(dsn, "SELECT COUNT(*) FROM cc_runs") == 21
        assert _n(dsn, "SELECT COUNT(*) FROM cc_runs WHERE client = 'sample' AND title LIKE 'Sample:%%'") == 20
        assert _n(dsn, "SELECT COUNT(*) FROM cc_workspace_budgets") == 4
        assert _n(dsn, "SELECT COUNT(*) FROM cc_guard_events") >= 4
        assert _n(dsn, "SELECT COUNT(*) FROM cc_delegations WHERE revoked_at IS NULL") == 3
        assert _n(dsn, "SELECT COUNT(*) FROM cc_workspace_departments m JOIN cc_departments d USING (department_id) WHERE d.name = 'Engineering'") == 2
        assert _n(dsn, "SELECT COUNT(*) FROM cc_audit_log WHERE action = 'sample_org.load'") == 1
        assert _n(dsn, "SELECT COUNT(*) FROM cc_principals WHERE principal_id LIKE 'sample-%%' AND status = 'active'") == 6
        assert _go(dsn, lines) == 0 and "already present" in lines[-2]  # idempotent
        assert _n(dsn, "SELECT COUNT(*) FROM cc_runs") == 21 and _n(dsn, "SELECT COUNT(*) FROM cc_departments WHERE name = 'Finance'") == 1
        assert _go(dsn, lines, remove=True) == 0, lines
        assert _n(dsn, "SELECT COUNT(*) FROM cc_runs") == 1  # only the real run is left
        for sql in ("SELECT COUNT(*) FROM cc_departments WHERE name IN ('Engineering','Finance','Customer Support')",
                    "SELECT COUNT(*) FROM cc_workspaces WHERE name LIKE 'Engineering %%' OR name LIKE 'Finance %%' OR name LIKE 'Support %%'",
                    "SELECT COUNT(*) FROM cc_delegations", "SELECT COUNT(*) FROM cc_workspace_budgets", "SELECT COUNT(*) FROM cc_sample_rows",
                    "SELECT COUNT(*) FROM cc_catalogs WHERE name LIKE 'Sample %%'", "SELECT COUNT(*) FROM cc_principals WHERE principal_id LIKE 'sample-%%'",
                    "SELECT COUNT(*) FROM cc_guard_events"):
            assert _n(dsn, sql) == 0, sql
        assert _n(dsn, "SELECT COUNT(*) FROM cc_workspaces") == 0 and _n(dsn, "SELECT COUNT(*) FROM cc_departments WHERE is_default") == 1  # only the real default is left
        assert _go(dsn, lines, fn=demo_levels.run) == 0  # `demo levels` still works (alias)
        assert _n(dsn, "SELECT COUNT(*) FROM cc_runs WHERE client = 'sample'") == 20


@requires_postgres
def test_never_merges_with_a_real_row_and_a_shared_install_with_real_work_needs_force(monkeypatch):
    lines: list = []
    with scratch_dsn("cc_test_sample") as dsn:
        _prepare(dsn)
        with psycopg.connect(dsn) as c:  # a real department with a sample name
            c.execute("INSERT INTO cc_departments (department_id, org_id, name, created_by) SELECT 'dep_real', org_id, 'Finance', 'me' FROM cc_organizations LIMIT 1")
            c.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "local")
        assert _go(dsn, lines, force=True) == 1 and "already used by your own rows" in lines[-1]  # force does not override
        assert _n(dsn, "SELECT COUNT(*) FROM cc_workspaces WHERE name = 'Finance Reporting'") == 0
        with psycopg.connect(dsn) as c:
            c.execute("DELETE FROM cc_departments WHERE department_id = 'dep_real'")
            c.execute("INSERT INTO cc_runs (run_id, title, cost_usd) VALUES (gen_random_uuid(), 'real work', 2)")
            c.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        assert _go(dsn, lines) == 1 and "looks like a real install" in lines[-1] and "--force" in lines[-1]
        assert _n(dsn, "SELECT COUNT(*) FROM cc_sample_rows") == 0  # nothing half-written
        assert _go(dsn, lines, force=True) == 0, lines
        assert _n(dsn, "SELECT COUNT(*) FROM cc_runs") == 21
        assert _go(dsn, lines, remove=True) == 0 and _n(dsn, "SELECT COUNT(*) FROM cc_runs") == 1


@requires_postgres
def test_admin_api_status_load_remove_and_who_may(monkeypatch):
    import _local_ws_world as lw
    from context_compiler.dashboard.auth import Role
    with scratch_dsn("cc_test_sample") as dsn:
        w = lw.make_world(monkeypatch, dsn)
        path = "/api/account/sample-org"
        s = w.client.get(path, headers=w.h(w.admin))
        assert s.status_code == 200, s.text
        body = s.json()
        assert body["present"] is False and body["plan"]["action"] == "create" and body["creates"]["workspaces"] == 4
        viewer = lw.account(w.app, dsn, Role.VIEWER, member="viewer")
        for method in ("get", "post", "delete"):  # administrators only
            assert getattr(w.client, method)(path, headers=w.h(viewer)).status_code in (401, 403), method
        r = w.client.post(path, headers=w.h(w.admin), json={})
        assert r.status_code == 200, r.text
        assert r.json()["action"] == "create" and r.json()["made"]["workspaces"] == 4
        s = w.client.get(path, headers=w.h(w.admin)).json()
        assert s["present"] is True and len(s["ids"]["workspaces"]) == 4 and len(s["ids"]["departments"]) == 3
        assert w.client.post(path, headers=w.h(w.admin), json={}).json()["action"] == "present"
        ws = w.client.get("/api/account/departments", headers=w.h(w.admin)).json()["departments"]
        assert {"Engineering", "Finance", "Customer Support"} <= {d["name"] for d in ws}
        d = w.client.delete(path, headers=w.h(w.admin))
        assert d.status_code == 200 and d.json()["removed"]["workspaces"] == 4, d.text
        assert w.client.get(path, headers=w.h(w.admin)).json()["present"] is False
        assert lw.sql(dsn, "SELECT COUNT(*) FROM cc_runs")[0][0] == 0
        # a name clash is refused with 409 and not forceable
        lw.sql(dsn, "INSERT INTO cc_departments (department_id, org_id, name, created_by) SELECT 'dep_real', org_id, 'Finance', 'me' FROM cc_organizations LIMIT 1")
        c = w.client.post(path, headers=w.h(w.admin), json={"force": True})
        assert c.status_code == 409 and c.json()["error"] == "name_taken" and c.json()["forceable"] is False


@requires_postgres
def test_shared_mode_api_writes_the_sample_org_under_the_tenant_role(monkeypatch):
    """A shared install runs every pooled connection as the fail-closed `cc_tenant` role (row-level security). The sample
    organization's load and exact removal go through that path: it must create and remove its rows there, and the org admin must still
    see them afterwards. A viewer is refused."""
    import _local_ws_world as lw
    from context_compiler import workspace_store as wstore
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import Role
    from _dash import auth, make_user, remote_client
    with scratch_dsn("cc_test_sample_sh") as dsn:
        lw.prepare(dsn)
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        assert app.state.install_mode == "shared"
        admin, viewer = make_user(app, Role.ADMIN), make_user(app, Role.VIEWER)
        with psycopg.connect(dsn) as c:
            wstore.mirror_users(c, [(admin.name, Role.ADMIN, True), (viewer.name, Role.VIEWER, True)], complete=False)
            c.commit()
            assert c.execute("SELECT rolname FROM pg_roles WHERE rolname = 'cc_tenant'").fetchone() is not None, "the tenant role exists"
        client = remote_client(app)
        path = "/api/account/sample-org"
        for method in ("get", "post", "delete"):
            assert getattr(client, method)(path, headers=auth(viewer.token)).status_code in (401, 403), method
        s = client.get(path, headers=auth(admin.token))
        assert s.status_code == 200 and s.json()["present"] is False and s.json()["plan"]["action"] == "create", s.text
        r = client.post(path, headers=auth(admin.token), json={})
        assert r.status_code == 200, r.text
        assert r.json()["action"] == "create" and r.json()["made"]["workspaces"] == 4
        assert _n(dsn, "SELECT COUNT(*) FROM cc_runs") == 20
        s = client.get(path, headers=auth(admin.token)).json()
        assert s["present"] is True and len(s["ids"]["workspaces"]) == 4 and len(s["ids"]["departments"]) == 3
        assert client.post(path, headers=auth(admin.token), json={}).json()["action"] == "present", "idempotent under the tenant role"
        d = client.delete(path, headers=auth(admin.token))
        assert d.status_code == 200 and d.json()["removed"]["workspaces"] == 4, d.text
        assert client.get(path, headers=auth(admin.token)).json()["present"] is False
        assert _n(dsn, "SELECT COUNT(*) FROM cc_runs") == 0
        assert _n(dsn, "SELECT COUNT(*) FROM cc_audit_log WHERE action IN ('sample_org_load', 'sample_org_remove')") == 3
