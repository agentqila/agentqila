"""The org-level widget query over HTTP in shared mode (two workspaces, calls with no run): an org admin sends
`filter.scope: "org"` with no workspace header and gets every workspace of their scope; a member of one workspace is
refused the org level and keeps today's workspace-scoped answer; the org admin with a workspace header still gets that
workspace only."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402
from test_metric_parity_pg import _seed  # noqa: E402


@pytest.fixture
def world(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_org_scope") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.commit()
            w, _app, _since, _now = _seed(c)
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        admin, member = make_user(app, Role.ADMIN), make_user(app, Role.VIEWER)
        with psycopg.connect(dsn) as c:
            wstore.mirror_users(c, [(admin.name, Role.ADMIN, True), (member.name, Role.VIEWER, True)], complete=False)
            wstore.set_member(c, w, member.name, "user", "setup")
            c.commit()
        yield remote_client(app), auth(admin.token), auth(member.token), w


def runs(c, headers, filt, header_ws=None):
    h = {**headers, **({"X-CC-Workspace": header_ws} if header_ws else {})}
    return c.post("/api/widgets/query", json={"spec": {"id": "a", "kind": "stat", "metric": "runs"}, "filter": {"window": "30d", **filt}}, headers=h)


def test_an_org_admin_without_a_workspace_header_gets_every_workspace(world):
    c, admin, member, w = world
    r = runs(c, admin, {"scope": "org"})
    assert r.status_code == 200 and r.json()["error"] is None, r.text
    assert r.json()["rows"] == [{"key": "", "value": 3}], "Finance's two runs and the default workspace's one"
    # the same admin with a workspace header and no scope: that workspace only (today's behaviour)
    # (the seeded workspace binds no namespace, so its run set may be empty: what matters is that it is not the org total)
    assert runs(c, admin, {}, w).json()["rows"] in ([], [{"key": "", "value": 2}])
    # the org level also answers the runs table and the unattributed calls
    t = c.post("/api/widgets/query", json={"spec": {"id": "t", "kind": "table", "source": "runs", "limit": 10, "sort": "cost_desc"},
                                           "filter": {"window": "30d", "scope": "org"}}, headers=admin)
    assert t.status_code == 200 and len(t.json()["rows"]) == 3
    u = c.post("/api/widgets/query", json={"spec": {"id": "u", "kind": "stat", "metric": "unattributed_calls"},
                                           "filter": {"window": "30d", "scope": "org"}}, headers=admin)
    assert u.json()["rows"] == [{"key": "", "value": 2}]


def test_a_workspace_member_is_refused_the_org_level_and_keeps_the_workspace_answer(world):
    c, admin, member, w = world
    r = runs(c, member, {"scope": "org"}, w)
    assert r.status_code == 403 and r.json()["error"] == "org_scope_needs_org_admin" and "rows" not in r.json()
    assert runs(c, member, {"scope": "org"}).status_code == 403, "with no workspace header either"
    mine = runs(c, member, {}, w)
    assert mine.status_code == 200 and mine.json()["rows"] in ([], [{"key": "", "value": 2}]), "never the org total"
    # the member's install-wide unattributed figure is not shown: a workspace view leaves it out unless org-wide
    u = c.post("/api/widgets/query", json={"spec": {"id": "u", "kind": "stat", "metric": "unattributed_calls"}, "filter": {"window": "30d"}},
               headers={**member, "X-CC-Workspace": w})
    assert u.status_code == 200 and u.json()["rows"] == [] and u.json()["empty"] is True


def test_an_org_admin_in_a_workspace_view_sees_the_install_wide_unattributed_figure(world):
    c, admin, member, w = world
    u = c.post("/api/widgets/query", json={"spec": {"id": "u", "kind": "stat", "metric": "unattributed_calls"}, "filter": {"window": "30d"}},
               headers={**admin, "X-CC-Workspace": w})
    assert u.status_code == 200 and u.json()["rows"] == [{"key": "", "value": 2}]


def test_the_csv_route_takes_the_org_level_too(world):
    c, admin, member, w = world
    r = c.post("/api/widgets/query.csv", json={"spec": {"id": "a", "kind": "stat", "metric": "runs"}, "filter": {"window": "30d", "scope": "org"}}, headers=admin)
    assert r.status_code == 200 and r.text.strip().splitlines() == ["key,value", ",3"]
    assert c.post("/api/widgets/query.csv", json={"spec": {"id": "a", "kind": "stat", "metric": "runs"}, "filter": {"scope": "org"}}, headers=member).status_code == 403
