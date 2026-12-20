"""The catalog tables on a scratch Postgres database (never ccdb): additive and idempotent DDL, the well-known
rows, run assignment with Legacy/Unassigned, grants, summaries and the snapshot cache."""
from __future__ import annotations

import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog, catalog_store as store

pytestmark = requires_postgres


@pytest.fixture
def conn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_cat") as dsn, psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        c.commit()
        yield c


def _run(c, parent=None, cost=1.0):
    rid = str(uuid.uuid4())
    c.execute("INSERT INTO cc_runs (run_id, parent_run_id, cost_usd) VALUES (%s, %s, %s)", (rid, parent, cost))
    return rid


def test_schema_twice_changes_nothing_and_seeds_the_well_known_rows(conn):
    store.ensure_schema(conn)
    conn.commit()
    version, nodes = store.read_nodes(conn)
    assert version == 1
    assert sorted(n["id"] for n in nodes) == ["cat_default", "cat_legacy", "ns_default", "ns_unassigned", "org_default"]
    assert conn.execute("SELECT COUNT(*) FROM cc_catalog_meta").fetchone()[0] == 1


def test_existing_tables_are_not_altered(conn):
    cols = {r[0] for r in conn.execute("""SELECT column_name FROM information_schema.columns
                                          WHERE table_name = 'cc_runs'""").fetchall()}
    assert not {c for c in cols if "namespace" in c or "catalog" in c or "org" in c.split("_")}


def test_a_run_without_an_assignment_is_unassigned_and_a_subagent_follows_its_parent(conn):
    root = _run(conn)
    child = _run(conn, parent=root)
    assert store.namespace_of_run(conn, root) == catalog.NS_UNASSIGNED
    cid = store.create_catalog(conn, "Finance", "admin")
    nid = store.create_namespace(conn, cid, "Payroll", "admin")
    assert store.assign_runs(conn, nid, [root], "admin") == 1
    assert store.namespace_of_run(conn, child) == nid
    assert store.namespace_of_run(conn, str(uuid.uuid4())) == catalog.NS_UNASSIGNED


def test_writes_bump_the_version_and_the_cache_rebuilds(conn):
    cache = store.SnapshotCache("shared")
    first = cache.get(conn)
    assert cache.get(conn) is first
    cid = store.create_catalog(conn, "Support", "admin")
    second = cache.get(conn)
    assert second is not first and second.version == first.version + 1
    admin = catalog.principal("root", "admin")
    assert cid in [n["id"] for n in catalog.tree(second, admin)]
    store.rename(conn, cid, "Customer Support")
    assert cache.get(conn).version == second.version + 1


def test_a_multibyte_name_within_the_character_limit_stores_and_builds_a_snapshot(conn):
    name = "財務" * 25  # 50 characters, 150 bytes
    cid = store.create_catalog(conn, name, "admin")
    snap = store.SnapshotCache("shared").get(conn)
    assert cid in [n["id"] for n in catalog.tree(snap, catalog.principal("root", "admin"))]


def test_names_are_unique_among_siblings_and_unknown_parents_are_refused(conn):
    cid = store.create_catalog(conn, "Finance", "admin")
    with pytest.raises(store.CatalogWriteError):
        store.create_catalog(conn, "Finance", "admin")
    conn.rollback()
    with pytest.raises(store.CatalogWriteError):
        store.create_namespace(conn, "cat_missing", "X", "admin")
    conn.rollback()
    with pytest.raises(store.CatalogWriteError):
        store.create_namespace(conn, cid, "\x00bad", "admin")


def test_grants_round_trip_and_feed_decisions(conn):
    cid = store.create_catalog(conn, "Finance", "admin")
    nid = store.create_namespace(conn, cid, "Payroll", "admin")
    store.set_grant(conn, "fin", cid, "read", "admin")
    store.set_grant(conn, "fin", cid, "content", "admin")  # replaces, never duplicates
    assert store.grants_for(conn, "fin") == [{"scope": cid, "privilege": "content"}]
    snap = store.SnapshotCache("shared").get(conn)
    who = catalog.principal("fin", "operator", store.grants_for(conn, "fin"))
    assert catalog.visible(snap, who, catalog.ORG_DEFAULT, "read")["namespaces"] == [nid]
    assert store.revoke_grant(conn, "fin", cid) is True
    who = catalog.principal("fin", "operator", store.grants_for(conn, "fin"))
    assert catalog.visible(snap, who, catalog.ORG_DEFAULT, "read")["namespaces"] == []
    with pytest.raises(store.CatalogWriteError):
        store.set_grant(conn, "fin", cid, "owner", "admin")


def test_summary_counts_assets_runs_spend_and_budget_per_namespace(conn):
    cid = store.create_catalog(conn, "Finance", "admin")
    nid = store.create_namespace(conn, cid, "Payroll", "admin")
    a = _run(conn, cost=2.5)
    _run(conn, cost=1.0)  # never assigned: Unassigned
    _run(conn, parent=a, cost=9.0)  # a subagent is not a root run
    store.assign_runs(conn, nid, [a], "admin")
    store.add_asset(conn, nid, "agent", "payroll-bot", "", "admin")
    store.set_budget(conn, nid, 100.0, "admin")
    s = store.namespace_summary(conn, [nid, catalog.NS_UNASSIGNED])
    assert s[nid] == {"assets": {"agent": 1}, "runs": 1, "month_usd": 2.5, "budget_usd": 100.0}
    assert s[catalog.NS_UNASSIGNED]["runs"] == 1 and s[catalog.NS_UNASSIGNED]["month_usd"] == 1.0
    assert [x["name"] for x in store.assets_in(conn, nid)] == ["payroll-bot"]
    with pytest.raises(store.CatalogWriteError):
        store.set_budget(conn, nid, -1, "admin")
    with pytest.raises(store.CatalogWriteError):
        store.add_asset(conn, nid, "spreadsheet", "x", "", "admin")


# --- slice 3: asset kinds of 16.10, asset detail, search, grants on a path ---------------------------------------


def test_new_asset_kinds_are_accepted(conn):
    assert set(store.ASSET_KINDS) == {"agent", "mcp_server", "tool", "prompt", "skill", "context_pack", "policy",
                                      "dataset", "a2ui_catalog"}
    a = store.add_asset(conn, "ns_default", "context_pack", "Refund policy pack", "", "admin")
    b = store.add_asset(conn, "ns_default", "a2ui_catalog", "Payments widgets", "", "admin")
    assert {r["kind"] for r in store.assets_in(conn, "ns_default")} == {"context_pack", "a2ui_catalog"}
    assert store.asset_get(conn, a)["kind"] == "context_pack" and store.asset_get(conn, b)["kind"] == "a2ui_catalog"


def test_unknown_kind_is_refused_as_before(conn):
    version = store.hierarchy_version(conn)
    with pytest.raises(store.CatalogWriteError) as e:
        store.add_asset(conn, "ns_default", "workflow", "x", "", "admin")
    assert str(e.value) == "kind must be one of: " + ", ".join(store.ASSET_KINDS)
    assert store.hierarchy_version(conn) == version
    assert store.assets_in(conn, "ns_default") == []


def test_asset_get_returns_the_row_or_none(conn):
    aid = store.add_asset(conn, "ns_default", "prompt", "Refund reply", "Answers a refund request", "alice")
    got = store.asset_get(conn, aid)
    assert set(got) == {"id", "kind", "name", "description", "namespace_id", "created_at", "created_by"}
    assert (got["id"], got["kind"], got["name"], got["description"], got["namespace_id"], got["created_by"]) == (
        aid, "prompt", "Refund reply", "Answers a refund request", "ns_default", "alice")
    assert isinstance(got["created_at"], str) and "T" in got["created_at"]
    assert store.asset_get(conn, "asset_" + "0" * 16) is None
    for bad in ("", "asset_", "asset_XYZ", "ns_default", "asset_" + "0" * 17, "asset_0000000000000000'--", None, 7):
        assert store.asset_get(conn, bad) is None


def test_search_escapes_like_metacharacters(conn):
    ids = {n: store.add_asset(conn, "ns_default", "prompt", n, "", "admin")
           for n in ("100% refund", "1000 refund", "pay_out", "payXout", "back\\slash", "backslash")}
    assert [r["name"] for r in store.search_assets(conn, ["ns_default"], "%", None, 50)[0]] == ["100% refund"]
    assert [r["name"] for r in store.search_assets(conn, ["ns_default"], "0%", None, 50)[0]] == ["100% refund"]
    assert [r["name"] for r in store.search_assets(conn, ["ns_default"], "y_o", None, 50)[0]] == ["pay_out"]
    assert [r["name"] for r in store.search_assets(conn, ["ns_default"], "k\\s", None, 50)[0]] == ["back\\slash"]
    assert {r["id"] for r in store.search_assets(conn, ["ns_default"], "REFUND", None, 50)[0]} == {
        ids["100% refund"], ids["1000 refund"]}


def test_search_matches_description_and_filters_kind(conn):
    p = store.add_asset(conn, "ns_default", "prompt", "Reply", "handles a chargeback", "admin")
    t = store.add_asset(conn, "ns_default", "tool", "chargeback_lookup", "", "admin")
    assert {r["id"] for r in store.search_assets(conn, ["ns_default"], "chargeback", None, 50)[0]} == {p, t}
    rows, _ = store.search_assets(conn, ["ns_default"], "chargeback", "tool", 50)
    assert rows == [{"id": t, "kind": "tool", "name": "chargeback_lookup", "namespace_id": "ns_default"}]


def test_search_only_reads_the_given_schemas(conn):
    cid = store.create_catalog(conn, "Finance", "admin")
    a = store.create_namespace(conn, cid, "Payments", "admin")
    b = store.create_namespace(conn, cid, "Payroll", "admin")
    mine = store.add_asset(conn, a, "prompt", "refund helper", "", "admin")
    store.add_asset(conn, b, "prompt", "refund secret", "", "admin")
    rows, truncated = store.search_assets(conn, [a], "refund", None, 50)
    assert [r["id"] for r in rows] == [mine] and truncated is False
    assert {r["namespace_id"] for r in store.search_assets(conn, [a, b], "refund", None, 50)[0]} == {a, b}


def test_search_orders_exact_name_first_and_reports_truncated(conn):
    for n in ("a refund", "b refund", "Refund", "c refund"):
        store.add_asset(conn, "ns_default", "prompt", n, "", "admin")
    rows, truncated = store.search_assets(conn, ["ns_default"], "refund", None, 50)
    assert [r["name"] for r in rows] == ["Refund", "a refund", "b refund", "c refund"] and truncated is False
    rows, truncated = store.search_assets(conn, ["ns_default"], "refund", None, 2)
    assert [r["name"] for r in rows] == ["Refund", "a refund"] and truncated is True
    rows, truncated = store.search_assets(conn, ["ns_default"], "refund", None, 4)
    assert len(rows) == 4 and truncated is False


def test_search_with_no_schemas_sends_no_query():
    class NoQuery:
        def execute(self, *a, **k):
            raise AssertionError("a query was sent")
    assert store.search_assets(NoQuery(), [], "refund", None, 20) == ([], False)
    assert store.search_assets(NoQuery(), ["ns_default"], "re\x00fund", None, 20) == ([], False)
    assert store.search_assets(NoQuery(), ["ns_default"], "refund", None, 0) == ([], False)
    assert store.grants_on(NoQuery(), []) == []
    assert store.asset_get(NoQuery(), "not an id") is None


def test_grants_on_node_and_ancestors_with_principal_kind(conn):
    cid = store.create_catalog(conn, "Finance", "admin")
    nid = store.create_namespace(conn, cid, "Payments", "admin")
    other = store.create_namespace(conn, cid, "Payroll", "admin")
    conn.execute("""INSERT INTO cc_principals (principal_id, kind, display_name) VALUES
                    ('grp_fin', 'group', 'Finance'), ('svc_bot', 'service_principal', 'Bot')""")
    store.set_grant(conn, "grp_fin", cid, "read", "admin")
    store.set_grant(conn, "svc_bot", nid, "manage", "admin")
    store.set_grant(conn, "alice", nid, "browse", "admin")         # no cc_principals row: R1 style user
    store.set_grant(conn, "bob", other, "read", "admin")            # a sibling: not on the path
    store.set_grant(conn, "carol", "org_default", "read", "admin")
    rows = store.grants_on(conn, [nid, cid, "org_default"])
    assert [(r["principal"], r["scope"], r["privilege"], r["principal_kind"]) for r in rows] == [
        ("grp_fin", cid, "read", "group"),
        ("alice", nid, "browse", "user"), ("svc_bot", nid, "manage", "service_principal"),
        ("carol", "org_default", "read", "user")]
    listed = {(g["principal"], g["scope"]): g for g in store.list_grants(conn)}
    for r in rows:
        assert {k: v for k, v in r.items() if k != "principal_kind"} == listed[(r["principal"], r["scope"])]
