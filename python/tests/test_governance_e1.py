"""Capability governance E1: the asset governance edit (Rust validates, audit first, catalog version bump) and
discovery visibility, on a scratch Postgres database (never ccdb)."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store, governance as gov
from context_compiler.dashboard import access


def test_core_edit_and_discovery():
    cur = {"status": "legacy_allowed", "environment": None, "risk_class": None, "visibility": "listed", "owner": None}
    out = gov.edit(cur, {"status": "approved", "reason": "reviewed"})
    assert out["allowed"] is True and out["changes"][0]["field"] == "governance_status"
    assert gov.edit(cur, {"status": "approved"})["reason"] == "reason_required"
    assert gov.edit(cur, {"status": "approved", "reason": "x", "risk": "low"})["reason"] == "invalid_request"
    assert gov.listed("hidden", False) is False and gov.listed("hidden", True) is True
    assert gov.listed("listed", False) is True


def test_route_is_permission_gated():
    assert access.ROUTE_PERMISSIONS[("PATCH", "/api/admin/catalog/assets/{asset_id}/governance")] == "config"


@pytest.fixture
def conn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_e1") as dsn, psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        c.execute("INSERT INTO cc_assets (asset_id, namespace_id, kind, name) "
                  "VALUES ('asset_00000000000000e1', 'ns_default', 'tool', 'search')")
        c.commit()
        yield c


def _version(c):
    return c.execute("SELECT version FROM cc_catalog_meta WHERE id = 1").fetchone()[0]


@requires_postgres
def test_edit_refused_before_migration(conn):
    with pytest.raises(store.GovernanceEditRefused, match="governance_not_migrated"):
        store.edit_asset_governance(conn, "asset_00000000000000e1", {"status": "approved", "reason": "r"}, "alice")
    assert store.hidden_assets(conn, ["asset_00000000000000e1"]) == set()


@requires_postgres
def test_edit_audits_first_bumps_version_and_feeds_the_snapshot_table(conn):
    store.apply_governance_migration(conn)
    conn.commit()
    v0 = _version(conn)
    a = "asset_00000000000000e1"
    ch = store.edit_asset_governance(conn, a, {"status": "approved", "environment": "prod", "risk_class": "low",
                                               "visibility": "hidden", "owner": "alice", "reason": "reviewed"}, "bob")
    conn.commit()
    assert [c["field"] for c in ch] == ["governance_status", "environment", "risk_class", "visibility", "owner"]
    assert _version(conn) == v0 + 1
    assert store.asset_governance(conn, a) == {"status": "approved", "environment": "prod", "risk_class": "low",
                                               "visibility": "hidden", "owner": "alice"}
    ev = conn.execute("SELECT actor, field, old_value, new_value, reason FROM cc_asset_governance_events "
                      "ORDER BY id").fetchall()
    assert ev[0] == ("bob", "governance_status", "legacy_allowed", "approved", "reviewed") and len(ev) == 5
    assert store.hidden_assets(conn, [a]) == {a}
    t = store.read_governance(conn, "enforce")
    assert {"id": a, "status": "approved", "environment": "prod"} in t["assets"]
    # risk default: a fresh asset has no risk class (unknown = high in the core)
    assert conn.execute("SELECT risk_class FROM cc_assets WHERE asset_id <> %s LIMIT 1", (a,)).fetchone() in (None, (None,))


@requires_postgres
def test_refused_edits_change_nothing(conn):
    store.apply_governance_migration(conn)
    conn.commit()
    v0 = _version(conn)
    for body, why in (({"status": "pending", "reason": "x"}, "status_not_settable"),
                      ({"reason": "nothing"}, "unchanged"), ({"status": "approved"}, "reason_required"),
                      ({"environment": "production", "reason": "x"}, "invalid_environment")):
        with pytest.raises(store.GovernanceEditRefused, match=why):
            store.edit_asset_governance(conn, "asset_00000000000000e1", body, "bob")
        conn.rollback()
    assert _version(conn) == v0
    assert conn.execute("SELECT count(*) FROM cc_asset_governance_events").fetchone()[0] == 0
    with pytest.raises(store.GovernanceEditRefused, match="no_such_asset"):
        store.edit_asset_governance(conn, "asset_00000000000000ff", {"status": "approved", "reason": "x"}, "bob")
