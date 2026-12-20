"""Admin scope ladders (docs/superpowers/specs/2026-11-24-admin-scope-ladders.md) on a scratch Postgres database: the
additive migration, scoped alert channels and their routing, the department rung of extensions and connectors,
and department budgets with the workspace headroom rule. Decisions are Rust's (cc_policy::scope_ladders); these tests
check that the rows reach it and come back."""
from __future__ import annotations

import json

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store, cost_store as cs, department_store, ext_store, integrations_store
from context_compiler import rule_actions as ra, scope_ladders as sl, workspace_store as ws

pytestmark = requires_postgres

USERS = [("alice", "admin", True), ("bob", "viewer", True)]


@pytest.fixture
def conn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_ladder") as dsn, psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        yield c


def _dept(c, dep: str, name: str) -> str:
    c.execute("INSERT INTO cc_departments (department_id, org_id, name, created_by) VALUES (%s, 'org_default', %s, 'alice')",
              (dep, name))
    return dep


def _workspace(c, name: str, dep: str = None) -> str:
    wid = ws.create_workspace(c, name, "", [], None, [], [], False, "alice", dep)
    c.commit()
    return wid


def test_the_migration_is_additive_and_applying_it_twice_changes_nothing(conn):
    from context_compiler.metrics.postgres import SCHEMA_SQL
    cols = {r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'cc_rule_channels'")}
    assert {"scope_kind", "scope_id", "fallback_only", "route"} <= cols
    conn.execute("INSERT INTO cc_rule_channels (id, kind) VALUES ('legacy', 'desktop')")
    before = conn.execute("SELECT id, scope_kind, scope_id, fallback_only, route FROM cc_rule_channels").fetchall()
    assert before == [("legacy", "org", "", False, "")]
    conn.execute(SCHEMA_SQL)
    conn.execute(SCHEMA_SQL)
    assert conn.execute("SELECT id, scope_kind, scope_id, fallback_only, route FROM cc_rule_channels").fetchall() == before
    for table in ("cc_extensions", "cc_extension_state", "cc_integration_connectors", "cc_integration_state",
                  "cc_integration_dead_letters", "cc_rule_channels"):
        defs = [r[0] for r in conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = %s::regclass AND contype = 'c' "
            "AND pg_get_constraintdef(oid) LIKE '%%scope_kind%%'", (table,))]
        assert len(defs) == 1 and "department" in defs[0], table


def test_a_scoped_channel_is_stored_read_back_and_routed(conn):
    dep = _dept(conn, "dep_fin", "Finance")
    w1 = _workspace(conn, "Fin One", dep)
    w2 = _workspace(conn, "Other")
    org = ra.merge_channel("ops", "desktop", {}, None, {"scope_kind": "org"})
    team = ra.merge_channel("ops-fin-one", "statusline", {}, None, {"scope_kind": "workspace", "scope_id": w1, "route": "ops"})
    dept = ra.merge_channel("ops-fin", "statusline", {}, None, {"scope_kind": "department", "scope_id": dep, "route": "ops"})
    fb = ra.merge_channel("ops-fallback", "statusline", {}, None, {"scope_kind": "org", "fallback_only": True, "route": "ops"})
    for ch in (org, team, dept, fb):
        conn.execute(ra.CHANNEL_UPSERT_SQL, (ch["id"], ch["kind"], json.dumps(ch["config"]), ch["scope_kind"], ch["scope_id"],
                                             ch["fallback_only"], ch["route"]))
    rows = conn.execute("SELECT id, kind, config FROM cc_rule_channels").fetchall()
    scopes = conn.execute(ra.CHANNEL_SCOPES_SQL).fetchall()
    chans = ra.channels_from_rows(rows, scopes)
    assert chans["ops-fin"]["scope_kind"] == "department" and chans["ops-fin"]["scope_id"] == dep
    assert chans["ops-fallback"]["fallback_only"] is True
    org_dept = sl.viewer_of(conn, w1)
    assert org_dept == ("org_default", dep)
    # the Finance workspace: its own channel, its department's, the org's (the fallback one stays out)
    assert sl.route_channels(chans.values(), "ops", workspace_id=w1, department_id=dep) == ["ops-fin-one", "ops-fin", "ops"]
    # a workspace of another department reaches the org channel and, nothing lower existing, the fallback one
    assert sl.route_channels(chans.values(), "ops", workspace_id=w2, department_id=sl.viewer_of(conn, w2)[1]) == ["ops", "ops-fallback"]


def test_a_channel_scope_the_engine_refuses_is_not_stored(conn):
    with pytest.raises(ValueError, match="scope_id_required"):
        ra.merge_channel("x", "desktop", {}, None, {"scope_kind": "workspace"})
    with pytest.raises(ValueError, match="fallback_only_org_only"):
        ra.merge_channel("x", "desktop", {}, None, {"scope_kind": "department", "scope_id": "d", "fallback_only": True})
    # an update that sends no scope keeps the stored one
    old = ra.merge_channel("y", "desktop", {}, None, {"scope_kind": "department", "scope_id": "dep_a"})
    again = ra.merge_channel("y", "desktop", {}, old)
    assert (again["scope_kind"], again["scope_id"]) == ("department", "dep_a")


def test_extensions_enable_at_a_department_and_the_ladder_picks_the_most_specific(conn):
    dep = _dept(conn, "dep_a", "A")
    w = _workspace(conn, "In A", dep)
    other = _workspace(conn, "Elsewhere")
    ext = "acme.pack"
    conn.execute("INSERT INTO cc_extensions (extension_id, version, name, kind, scope_kind, scope_id) "
                 "VALUES (%s, '1.0.0', 'Pack', 'pack', 'system', '')", (ext,))
    ext_store.create_state(conn, ext, ("org", "org_default", "org_default", None), state="enabled", risky=False, actor="alice")
    ext_store.create_state(conn, ext, ("department", dep, "org_default", None), state="enabled", risky=False, actor="alice")
    assert ext_store.effective_scope(conn, ext, w)["scope_kind"] == "department"
    assert ext_store.effective_scope(conn, ext, other)["scope_kind"] == "org"
    ext_store.create_state(conn, ext, ("workspace", w, "org_default", w), state="enabled", risky=False, actor="alice")
    assert ext_store.effective_scope(conn, ext, w)["scope_kind"] == "workspace"
    assert ext_store.LEVEL_OF["department"] == "department"


def test_connectors_can_be_created_at_a_department_and_resolve_for_its_workspaces(conn):
    dep = _dept(conn, "dep_b", "B")
    w = _workspace(conn, "In B", dep)
    body = {"kind": "alert_slack", "name": "team slack", "scope": "department", "department_id": dep,
            "config": {"webhook_url": "env:CC_TEST_SLACK"}}
    row = integrations_store.create(conn, body, org_id="org_default", actor="alice", shared=True,
                                    workspace_ok=lambda _w: True, department_ok=lambda d: d == dep)
    assert (row["scope_kind"], row["scope_id"]) == ("department", dep)
    with pytest.raises(integrations_store.ConnectorError):
        integrations_store.create(conn, {**body, "name": "bad", "department_id": "dep_nope"}, org_id="org_default", actor="alice",
                                  shared=True, workspace_ok=lambda _w: True, department_ok=lambda d: d == dep)
    eff = integrations_store.effective_for_workspace(conn, w)
    assert [r["connector_id"] for r in eff["chain"]] == [row["connector_id"]]
    assert integrations_store.effective_for_workspace(conn, _workspace(conn, "Elsewhere"))["winner"] is None


def test_department_budget_figures_and_the_workspace_headroom_rule(conn):
    dep = _dept(conn, "dep_c", "C")
    w1, w2 = _workspace(conn, "C one", dep), _workspace(conn, "C two", dep)
    cs.put_budget(conn, w1, "40", actor="alice")
    b = cs.put_department_budget(conn, dep, "100", 75, "block", "alice")
    assert (b["limit_usd"], b["warn_pct"], b["enforce"]) == ("100.00", 75, "block")
    st = sl.department_budget(conn, dep, {w1: 10.0, w2: 5.0})
    assert (st["spent_usd"], st["headroom_usd"], st["allocated_usd"], st["allocatable_usd"], st["status"]) == (15.0, 85.0, 40.0, 60.0, "ok")
    # a non-admin may give the second workspace at most what is left to allocate
    cs.put_budget(conn, w2, "60", actor="dept-admin", org_admin=False)
    with pytest.raises(cs.CostWriteError, match="exceeds_department_headroom"):
        cs.put_budget(conn, w2, "60.01", actor="dept-admin", org_admin=False)
    # an organization admin is never refused; the department then reads over-allocated
    cs.put_budget(conn, w2, "500", actor="alice", org_admin=True)
    assert sl.department_budget(conn, dep)["over_allocated"] is True
    # a department without a budget never refuses
    other = _workspace(conn, "Free")
    cs.put_budget(conn, other, "9999", actor="dept-admin", org_admin=False)
    # audited, listed, removed
    actions = [r[0] for r in conn.execute("SELECT action FROM cc_audit_log WHERE resource_id = %s", (dep,))]
    assert actions == ["department_budget.set"]
    assert [x["department_id"] for x in cs.list_department_budgets(conn)] == [dep]
    assert cs.delete_department_budget(conn, dep, "alice") is True
    assert cs.get_department_budget(conn, dep) is None
    assert cs.delete_department_budget(conn, dep, "alice") is False


def test_department_budget_input_is_validated(conn):
    dep = _dept(conn, "dep_d", "D")
    for bad in ("0", "-1", "abc", "10000001", True):
        with pytest.raises(cs.CostWriteError):
            cs.put_department_budget(conn, dep, bad)
    with pytest.raises(cs.CostWriteError, match="invalid_warn_pct"):
        cs.put_department_budget(conn, dep, "5", 0)
    with pytest.raises(cs.CostWriteError, match="invalid_enforce"):
        cs.put_department_budget(conn, dep, "5", 80, "kill")
    with pytest.raises(cs.CostWriteError, match="department_not_found"):
        cs.put_department_budget(conn, "dep_missing", "5")
    conn.execute("UPDATE cc_departments SET status = 'archived' WHERE department_id = %s", (dep,))
    with pytest.raises(cs.CostWriteError, match="department_archived"):
        cs.put_department_budget(conn, dep, "5")


def test_the_org_tree_node_data_carries_department_budgets(conn):
    from context_compiler import org_tree_api
    dep = _dept(conn, "dep_e", "E")
    cs.put_department_budget(conn, dep, "250", 90, "warn", "alice")
    conn.commit()  # node_data rolls back when a table it reads is missing
    data = org_tree_api.node_data(conn)
    assert data["department_budget"][dep] == {"limit_usd": 250.0, "warn_pct": 90, "enforce": "warn"}


def test_the_new_routes_are_in_both_route_tables():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ACCOUNT, ROUTE_SCOPES
    for key in (("GET", "/api/account/department-budgets"), ("PUT", "/api/account/department-budgets/{department_id}"),
                ("DELETE", "/api/account/department-budgets/{department_id}"), ("GET", "/api/account/scope-options")):
        assert ROUTE_PERMISSIONS[key] == "config", key
        assert ROUTE_SCOPES[key] == ACCOUNT, key
