"""Capability governance G2: duplicated names resolve to one bound registration (Rust), the binding writer
(validated, audited first, version bump) on a scratch Postgres database (never ccdb), and the gate over it."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog, catalog_store as store, governance as gov
from context_compiler.dashboard import access

NODES = [{"id": "org_default", "parent": None, "name": "Acme"}, {"id": "cat_ops", "parent": "org_default", "name": "Ops"},
         {"id": "ns_a", "parent": "cat_ops", "name": "A"}, {"id": "ns_b", "parent": "cat_ops", "name": "B"}]
WS = [{"id": "ws_ops", "name": "Ops", "status": "active"}]
BIND = [{"workspace": "ws_ops", "catalog": "cat_ops", "access": "read_write"}]
REG = [{"asset_id": "asset_a", "kind": "tool", "name": "search", "namespace": "ns_a"},
       {"asset_id": "asset_b", "kind": "tool", "name": "search", "namespace": "ns_b"}]
ASSETS = [{"id": "asset_a", "namespace": "ns_a"}, {"id": "asset_b", "namespace": "ns_b"}]
ALICE = catalog.principal2("alice", "operator", "user", [], [{"scope": "cat_ops", "privilege": "read", "via": None}],
                           [{"workspace": "ws_ops", "ws_role": "user", "via": None}])


def _withheld(bindings):
    t = {"mode": "enforce", "assets": [{"id": "asset_a", "status": "approved", "environment": "*"},
                                       {"id": "asset_b", "status": "legacy_allowed", "environment": "*"}],
         "principals": {"alice": "prod"}, "bindings": bindings}
    snap = catalog.snapshot("shared", NODES, 1, WS, BIND, REG, "allow", assets=ASSETS, governance=t)
    out = catalog.tool_gate(snap, [ALICE], "ws_ops", "anthropic_messages").filter_request({"tools": [{"name": "search"}]})
    return [(w["reason"], w.get("asset_id")) for w in out["report"]["withheld"]]


def test_gate_refuses_an_unbound_duplicate_and_follows_the_binding():
    assert _withheld({}) == [("ambiguous_target", None)]
    assert _withheld({"tool:search": "asset_a"}) == []
    assert _withheld({"tool:search": "asset_b"}) == [("legacy_not_approved", "asset_b")]


def test_bind_validation_and_route_gate():
    assert gov.bind(["a", "b"], "a", "approved one")["allowed"] is True
    assert gov.bind(["a", "b"], "c", "x")["reason"] == "not_a_candidate"
    assert access.ROUTE_PERMISSIONS[("PUT", "/api/admin/catalog/tool-bindings")] == "config"


@requires_postgres
def test_binding_writer_audits_first_bumps_and_feeds_the_table():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_g2") as dsn, psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        c.execute("INSERT INTO cc_namespaces (namespace_id, catalog_id, name) VALUES ('ns_b', 'cat_default', 'B')")
        c.execute("INSERT INTO cc_assets (asset_id, namespace_id, kind, name) VALUES "
                  "('asset_00000000000000a1', 'ns_default', 'tool', 'search'), "
                  "('asset_00000000000000b1', 'ns_b', 'tool', 'search'), "
                  "('asset_00000000000000c1', 'ns_default', 'tool', 'solo')")
        c.commit()
        with pytest.raises(store.GovernanceEditRefused, match="governance_not_migrated"):
            store.bind_tool(c, "tool", "search", "asset_00000000000000a1", "r", "root")
        c.rollback()
        store.apply_governance_migration(c)
        c.commit()
        v0 = c.execute("SELECT version FROM cc_catalog_meta").fetchone()[0]
        out = store.bind_tool(c, "tool", "search", "asset_00000000000000a1", "the approved one", "root")
        c.commit()
        assert out["previous"] is None and out["binding_key"] == "tool:search"
        assert c.execute("SELECT version FROM cc_catalog_meta").fetchone()[0] == v0 + 1
        assert store.read_governance(c, "enforce")["bindings"] == {"tool:search": "asset_00000000000000a1"}
        ev = c.execute("SELECT actor, field, new_value, reason FROM cc_asset_governance_events").fetchall()
        assert ev == [("root", "binding", "tool:search", "the approved one")]
        for args, why in ((("tool", "solo", "asset_00000000000000c1", "x"), "not_ambiguous"),
                          (("tool", "search", "asset_00000000000000c1", "x"), "not_a_candidate"),
                          (("tool", "search", "asset_00000000000000a1", "again"), "unchanged"),
                          (("tool", "search", "asset_00000000000000b1", " "), "reason_required"),
                          (("prompt", "search", "asset_00000000000000b1", "x"), "invalid_kind")):
            with pytest.raises(store.GovernanceEditRefused, match=why):
                store.bind_tool(c, *args, "root")
            c.rollback()
        assert c.execute("SELECT count(*) FROM cc_asset_governance_events").fetchone()[0] == 1


# --- review round: adversarial and multi-org ---------------------------------------------------------------------

def test_gate_bound_to_a_pending_or_quarantined_asset_stays_refused():
    for status, why in (("pending", "asset_not_approved"), ("quarantined", "asset_quarantined")):
        t = {"mode": "enforce", "assets": [{"id": "asset_a", "status": "approved", "environment": "*"},
                                           {"id": "asset_b", "status": status, "environment": "*"}],
             "principals": {"alice": "prod"}, "bindings": {"tool:search": "asset_b"}}
        snap = catalog.snapshot("shared", NODES, 1, WS, BIND, REG, "allow", assets=ASSETS, governance=t)
        out = catalog.tool_gate(snap, [ALICE], "ws_ops", "anthropic_messages").filter_request(
            {"tools": [{"name": "search"}]})
        assert [(w["reason"], w["asset_id"]) for w in out["report"]["withheld"]] == [(why, "asset_b")]


def test_gate_mcp_server_duplicate_needs_a_binding():
    reg = [{"asset_id": "asset_a", "kind": "mcp_server", "name": "srv", "namespace": "ns_a"},
           {"asset_id": "asset_b", "kind": "mcp_server", "name": "srv", "namespace": "ns_b"}]
    for bindings, want in (({}, ["ambiguous_target"]), ({"mcp_server:srv": "asset_a"}, [])):
        t = {"mode": "enforce", "assets": [{"id": "asset_a", "status": "approved", "environment": "*"},
                                           {"id": "asset_b", "status": "approved", "environment": "*"}],
             "principals": {"alice": "prod"}, "bindings": bindings}
        snap = catalog.snapshot("shared", NODES, 1, WS, BIND, reg, "allow", assets=ASSETS, governance=t)
        out = catalog.tool_gate(snap, [ALICE], "ws_ops", "anthropic_messages").filter_request(
            {"tools": [{"name": "mcp__srv__t"}]})
        assert [w["reason"] for w in out["report"]["withheld"]] == want


def _g2_db(c):
    from context_compiler.metrics.postgres import SCHEMA_SQL
    c.execute(SCHEMA_SQL)
    store.ensure_schema(c)
    c.execute("INSERT INTO cc_namespaces (namespace_id, catalog_id, name) VALUES ('ns_b', 'cat_default', 'B')")
    c.execute("INSERT INTO cc_assets (asset_id, namespace_id, kind, name) VALUES "
              "('asset_00000000000000a1', 'ns_default', 'tool', 'search'), "
              "('asset_00000000000000b1', 'ns_b', 'tool', 'search'), "
              "('asset_00000000000000a2', 'ns_default', 'mcp_server', 'srv'), "
              "('asset_00000000000000b2', 'ns_b', 'mcp_server', 'srv')")
    store.apply_governance_migration(c)
    c.commit()


@requires_postgres
def test_binding_adversarial_cases():
    import psycopg
    with scratch_dsn("cc_g2a") as dsn, psycopg.connect(dsn) as c:
        _g2_db(c)
        for args, why in ((("tool", 7, "asset_00000000000000a1", "x"), "invalid_body"),
                          (("tool", "search", None, "x"), "invalid_body")):
            with pytest.raises(store.GovernanceEditRefused, match=why):
                store.bind_tool(c, *args, "root")
            c.rollback()
        assert store.bind_tool(c, "mcp_server", "srv", "asset_00000000000000b2", "pick b", "root")["binding_key"] \
            == "mcp_server:srv"
        store.bind_tool(c, "tool", "search", "asset_00000000000000b1", "pick b", "root")
        c.commit()
        # rename the bound asset: no longer a candidate -> the core answers ambiguous (stale binding, no fallback)
        c.execute("UPDATE cc_assets SET name = 'search_old' WHERE asset_id = 'asset_00000000000000b1'")
        c.commit()
        t = store.read_governance(c, "enforce")
        regs = [{"asset_id": "asset_00000000000000a1", "kind": "tool", "name": "search", "namespace": "ns_default"}]
        assert t["bindings"]["tool:search"] == "asset_00000000000000b1"
        assert gov.check(_bound_snapshot(t, regs), ["asset_00000000000000a1", "asset_00000000000000b1"],
                         ["alice"])["reason"] in ("ambiguous_target", "legacy_not_approved")


def _bound_snapshot(t, regs):
    nodes = [{"id": "org_default", "parent": None, "name": "Acme"},
             {"id": "cat_default", "parent": "org_default", "name": "Default"},
             {"id": "ns_default", "parent": "cat_default", "name": "Default"}]
    return catalog.snapshot("shared", nodes, 1, [], [], regs, "allow",
                            assets=[{"id": r["asset_id"], "namespace": r["namespace"]} for r in regs], governance=t)


@requires_postgres
def test_binding_refused_on_a_multi_org_install():
    import psycopg
    with scratch_dsn("cc_g2m") as dsn, psycopg.connect(dsn) as c:
        _g2_db(c)
        c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_other', 'Other')")
        c.commit()
        with pytest.raises(store.GovernanceEditRefused, match="multi_org_not_supported"):
            store.bind_tool(c, "tool", "search", "asset_00000000000000a1", "x", "root")
        c.rollback()
        # the same answer for a name that does not exist: no existence confirmation across orgs
        with pytest.raises(store.GovernanceEditRefused, match="multi_org_not_supported"):
            store.bind_tool(c, "tool", "nope", "asset_00000000000000ff", "x", "root")


@requires_postgres
def test_two_concurrent_binds_have_one_consistent_winner():
    import threading
    import psycopg
    with scratch_dsn("cc_g2c") as dsn:
        with psycopg.connect(dsn) as c:
            _g2_db(c)
        results, barrier = [], threading.Barrier(2)

        def bind(asset):
            with psycopg.connect(dsn) as c:
                barrier.wait()
                try:
                    results.append(store.bind_tool(c, "tool", "search", asset, "race", "u_" + asset[-2:]))
                    c.commit()
                except store.GovernanceEditRefused as e:
                    results.append(str(e))
                    c.rollback()
        ts = [threading.Thread(target=bind, args=(a,)) for a in ("asset_00000000000000a1", "asset_00000000000000b1")]
        [t.start() for t in ts]
        [t.join() for t in ts]
        with psycopg.connect(dsn) as c:
            final = c.execute("SELECT asset_id FROM cc_tool_bindings WHERE binding_key = 'tool:search'").fetchone()[0]
            ev = c.execute("SELECT old_value, new_value FROM cc_asset_governance_events WHERE field = 'binding' "
                           "ORDER BY id").fetchall()
            ids = [r[0] for r in c.execute("SELECT asset_id FROM cc_asset_governance_events WHERE field = 'binding' "
                                           "ORDER BY id").fetchall()]
        # serialized by FOR UPDATE: the second sees the first's binding as `previous`; the last writer wins
        assert len(ev) == 2 and ev[0][0] is None and ev[1][0] == ids[0] and final == ids[1]


@requires_postgres
def test_tenant_role_can_read_the_bindings():
    import psycopg
    from context_compiler import rls
    assert rls.TENANCY["cc_tool_bindings"] == "global_config"
    with scratch_dsn("cc_g2r") as dsn, psycopg.connect(dsn) as c:
        _g2_db(c)
        rls.ensure_roles(c)
        c.commit()
        c.execute(f"SET ROLE {rls.TENANT_ROLE}")
        assert c.execute("SELECT count(*) FROM cc_tool_bindings").fetchone() == (0,)
        c.execute("RESET ROLE")
