"""C3 R3 Databricks connector sync against a fake Databricks (fake_databricks.py) on a scratch Postgres database."""
import contextlib
import json
import logging

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from fake_databricks import FakeDatabricks
from context_compiler import catalog_store as store, connector_store as cn, connector_sync as sync_mod

pytestmark = requires_postgres
USERS = [("alice", "admin", True)]
HOST = "https://adb-1.azuredatabricks.net"
SECRET = "s3cr3t-Value-ZQX-7731"
T0 = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("CC_DBX_LAKE", SECRET)
    sync_mod.clear_token_cache()
    yield
    sync_mod.clear_token_cache()


@pytest.fixture
def dsn():
    with scratch_dsn("cc_csync") as d:
        import psycopg
        from context_compiler.metrics.postgres import SCHEMA_SQL
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, USERS)
            c.commit()
        yield d


@pytest.fixture
def conn(dsn):
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as c:
        yield c


def _principal(c, pid, kind, external_id, source="entra", status="active"):
    c.execute("""INSERT INTO cc_principals (principal_id, kind, source, external_id, status)
                 VALUES (%s, %s, %s, %s, %s)""", (pid, kind, source, external_id, status))


def _connector(c, ref="env:CC_DBX_LAKE"):
    return cn.create_connector(c, "Lakehouse", HOST, "client-1", ref, "alice")


def _world(c):
    """AQ principals and a Databricks workspace (see the expectations in the tests)."""
    _principal(c, "p-alice", "user", "oid-alice")
    _principal(c, "analysts", "group", "oid-analysts")
    fake = FakeDatabricks(HOST, "client-1", SECRET, page_size=2)
    fake.add_user("alice@x.com", "oid-alice")
    fake.add_user("bob@x.com")                      # no externalId: unmatched
    fake.add_user("carol@x.com", "oid-carol")       # no AQ principal with that id: unmatched
    fake.add_group("analysts", "oid-analysts")
    fake.add_service_principal("app-123")           # unmatched service principal
    fake.add("catalog", "main", owner="alice@x.com", comment="Main catalog")
    for s in ("main.sales", "main.hr", "main.ops"):
        fake.add("schema", s, owner="", comment=None)
    fake.add("table", "main.sales.orders", owner="bob@x.com", comment="Orders")
    fake.add("view", "main.sales.v_orders")
    fake.add("volume", "main.sales.files")
    fake.add("function", "main.sales.score")
    fake.add("registered_model", "main.sales.churn")
    fake.add("table", "main.hr.people")
    # grants
    fake.grant("catalog", "main", "alice@x.com", "USE CATALOG", "USE SCHEMA", "BROWSE")
    fake.grant("catalog", "main", "analysts", "USE CATALOG")
    fake.grant("catalog", "main", "app-123", "BROWSE")
    fake.grant("schema", "main.sales", "analysts", "USE SCHEMA", "SELECT", "CREATE TABLE")
    fake.grant("table", "main.sales.orders", "alice@x.com", "SELECT")
    fake.grant("table", "main.sales.orders", "bob@x.com", "SELECT")
    fake.grant("table", "main.sales.orders", "carol@x.com", "SELECT")
    fake.grant("volume", "main.sales.files", "alice@x.com", "MODIFY", "APPLY TAG", "WRITE VOLUME")
    fake.grant("function", "main.sales.score", "analysts", "EXECUTE")
    # tags
    fake.tag("catalog", "main", "Confidential")
    fake.tag("table", "main.sales.orders", "pii")
    fake.tag("table", "main.sales.orders", "class", "Secret")
    return fake


EXPECTED_GRANTS = {
    ("p-alice", "main.sales", "browse"), ("p-alice", "main.hr", "browse"), ("p-alice", "main.ops", "browse"),
    ("p-alice", "main.sales.orders", "read"),
    ("analysts", "main.sales.orders", "read"), ("analysts", "main.sales.v_orders", "read"),
    ("analysts", "main.sales.score", "read"),
}
EXPECTED_LABELS = {
    ("main.sales", "confidential"), ("main.hr", "confidential"), ("main.ops", "confidential"),
    ("main.sales.orders", "pii"), ("main.sales.orders", "class"), ("main.sales.orders", "class=secret"),
    ("main.sales.churn", "model"), ("main.sales.score", "uc:function"),
}


def _grants(c, cid):
    return {(g["principal"], g["full_name"], g["privilege"]) for g in cn.current_mirror(c, cid)["grants"]}


def _labels(c, cid):
    return {(lab["full_name"], lab["label"]) for lab in cn.current_mirror(c, cid)["labels"]}


def _epoch(c):
    return int(c.execute("SELECT epoch FROM cc_auth_meta WHERE id = 1").fetchone()[0])


def _version(c):
    return store.hierarchy_version(c)


def _rows(c, table, cid):
    return c.execute(f"SELECT * FROM {table} WHERE connector_id = %s", (cid,)).fetchall()


def test_a_full_sync_mirrors_namespaces_assets_grants_and_labels(dsn, conn):
    fake = _world(conn)
    cid = _connector(conn)
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert out["outcome"] == "ok", out
    cat = cn.get_connector(conn, cid)
    assert cat["status"] == "ok" and cat["last_sync_at"] and cat["last_error_code"] is None
    spaces = {r[0] for r in conn.execute("SELECT name FROM cc_namespaces WHERE catalog_id = %s", (cat["catalog_id"],))}
    assert spaces == {"main.sales", "main.hr", "main.ops"}
    assets = {(n, k) for n, k in conn.execute(
        """SELECT a.name, a.kind FROM cc_assets a JOIN cc_namespaces n ON n.namespace_id = a.namespace_id
           WHERE n.catalog_id = %s""", (cat["catalog_id"],))}
    assert assets == {("orders", "dataset"), ("v_orders", "dataset"), ("files", "dataset"), ("score", "dataset"),
                      ("churn", "dataset"), ("people", "dataset")}
    nodes = {n["source_full_name"]: n for n in cn.current_mirror(conn, cid)["nodes"]}
    assert nodes["main.sales.orders"] == {"source_full_name": "main.sales.orders", "source_type": "table",
                                          "owner": "bob@x.com", "comment": "Orders"}
    assert nodes["main.sales.v_orders"]["source_type"] == "view"
    assert nodes["main.sales.churn"]["source_type"] == "registered_model"
    assert _grants(conn, cid) == EXPECTED_GRANTS
    assert {r[0] for r in conn.execute("SELECT DISTINCT granted_by FROM cc_catalog_grants WHERE principal IN "
                                       "('p-alice', 'analysts')")} == {"connector:" + cid}
    assert _labels(conn, cid) == EXPECTED_LABELS
    run = cn.list_runs(conn, cid)[0]
    assert run["outcome"] == "ok" and run["nodes_added"] == 9 and run["grants_added"] == len(EXPECTED_GRANTS)
    assert run["labels_added"] == len(EXPECTED_LABELS) and run["nodes_skipped"] == 0
    assert out["counts"]["nodes_added"] == 9


def test_mirrored_functions_are_not_llm_tools(dsn, conn):
    """A Unity Catalog function is a `dataset` asset labelled `uc:function`, never a tool registration: the tool
    registry, the tool verdicts and the auth epoch are what they were before the sync."""
    from context_compiler import catalog, tool_access_api, tool_access_store as tas
    fake = _world(conn)
    fake.add("function", "main.sales.search")
    fake.grant("function", "main.sales.search", "analysts", "EXECUTE")
    fake.add("function", "main.sales.my fn!")  # not a tool name: mirrored all the same (it is no tool)
    other = store.create_catalog(conn, "Tools", "alice")
    hand = tas.register_tool(conn, store.create_namespace(conn, other, "agents", "alice"), "tool", "search", "", "a")
    chains = ([], catalog.principal2("bob", "viewer", memberships=[{"workspace": "ws_default"}]),
              catalog.principal2("ann", "viewer", grants=[{"scope": other, "privilege": "read"}],
                                 memberships=[{"workspace": "ws_default"}]))

    def verdicts():
        snap, _, _ = tool_access_api._ToolSnapshotCache("shared").get(conn)
        return [catalog.tool_filter(snap, ch, "ws_default", ["search", "score"]) for ch in chains]

    before, registry, epoch = verdicts(), tas.read_registry(conn)[0], _epoch(conn)
    assert all("score" in v["allowed"] and "score" in v["unregistered"] for v in before)  # unregistered: allow
    cid = _connector(conn)
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert out["outcome"] == "ok" and out["withdrew"] is False and _epoch(conn) == epoch
    assert verdicts() == before
    assert tas.read_registry(conn)[0] == registry and [r["asset_id"] for r in registry] == [hand]
    assert [r["asset_id"] for r in tas.registrations(conn)] == [hand]
    cat = cn.catalog_id_for(cid)
    kinds = dict(conn.execute("""SELECT a.name, a.kind FROM cc_assets a JOIN cc_namespaces n
                                 ON n.namespace_id = a.namespace_id WHERE n.catalog_id = %s""", (cat,)).fetchall())
    assert kinds["search"] == kinds["score"] == kinds["my fn!"] == "dataset"
    assert {("main.sales.search", "uc:function"), ("main.sales.my fn!", "uc:function")} <= _labels(conn, cid)
    assert ("analysts", "main.sales.search", "read") in _grants(conn, cid)


def test_what_the_mirror_enforces_schema_browse_and_per_object_read(dsn, conn):
    """What takes effect, stated plainly. The schema-level `browse` (alice: BROWSE on catalog `main`) shows the mirrored
    schemas. The per-object `read` (contract 5 asset-scoped grants) opens exactly that object: bob holds USE CATALOG +
    USE SCHEMA + SELECT on one table and no BROWSE; he opens that table, sees its schema's name, and nothing else. No
    namespace decision widens: neither reads the schema as a whole."""
    from context_compiler import catalog, workspace_store
    from context_compiler.dashboard import scope
    fake = _world(conn)
    _principal(conn, "p-bob", "user", "oid-bob")
    fake.add_user("bob@x.mrs", "oid-bob")
    fake.grant("catalog", "main", "bob@x.mrs", "USE CATALOG")
    fake.grant("schema", "main.sales", "bob@x.mrs", "USE SCHEMA")
    fake.grant("table", "main.sales.orders", "bob@x.mrs", "SELECT")
    cid = _connector(conn)
    assert sync_mod.sync(dsn, cid, http=fake, now=T0)["outcome"] == "ok"
    ids = dict(conn.execute("SELECT source_full_name, node_id FROM cc_connector_nodes WHERE connector_id = %s",
                            (cid,)).fetchall())
    sales, hr = ids["main.sales"], ids["main.hr"]
    orders, v_orders = ids["main.sales.orders"], ids["main.sales.v_orders"]
    assert conn.execute("SELECT privilege, granted_by FROM cc_catalog_grants WHERE principal = 'p-alice' "
                        "AND scope_id = %s", (orders,)).fetchone() == ("read", "connector:" + cid)
    assert sorted(store.grants_for(conn, "p-bob"), key=str) == [{"scope": orders, "privilege": "read"}]
    cat = cn.catalog_id_for(cid)
    workspace_store.set_binding(conn, "ws_default", cat, "read_only", "t")
    for who in ("p-alice", "p-bob"):
        workspace_store.set_member(conn, "ws_default", who, "user", "t")
    snap = store.SnapshotCache("shared").get(conn)  # the explorer's snapshot: the assets part comes from cc_assets

    def p2(sub):
        return scope.principal_of(conn, {"sub": sub, "role": "viewer"})[1]

    alice, bob = p2("p-alice"), p2("p-bob")
    leaves = {n: i for n, i in ids.items() if n.count(".") == 2}
    # alice: browse on every mirrored schema; her SELECT opens orders, and only orders
    assert catalog.ws_decide(snap, alice, "ws_default", sales, "browse")["allowed"] is True
    assert catalog.ws_decide(snap, alice, "ws_default", sales, "read")["allowed"] is False
    opened = {n for n, i in leaves.items() if catalog.asset_decide(snap, alice, "ws_default", i, "read")["allowed"]}
    assert opened == {"main.sales.orders"}
    # bob: no BROWSE anywhere; his SELECT on the table opens it and shows main.sales by name (browse), nothing else
    d = catalog.asset_decide(snap, bob, "ws_default", orders, "read")
    assert d["allowed"] is True and d["effective"]["source"] == {"kind": "grant", "on": orders, "granted": "read"}
    opened = {n for n, i in leaves.items() if catalog.asset_decide(snap, bob, "ws_default", i, "read")["allowed"]}
    assert opened == {"main.sales.orders"}
    assert catalog.asset_decide(snap, bob, "ws_default", v_orders, "read")["allowed"] is False
    assert catalog.ws_decide(snap, bob, "ws_default", sales, "browse")["allowed"] is False  # A2: no widening
    assert catalog.ws_visible_v5(snap, bob, "ws_default", None, "browse")["namespaces"] == [sales]
    assert catalog.ws_visible(snap, bob, "ws_default", None, "browse")["namespaces"] == []  # contract 2 unchanged
    assert catalog.ws_visible_v5(snap, bob, "ws_default", None, "read")["namespaces"] == []
    tree = {n["id"]: n for n in catalog.tree_v5(snap, bob)}
    assert tree[sales]["privilege"] == "browse" and hr not in tree
    assert {n["kind"] for n in tree.values()} == {"org", "catalog", "namespace"}
    assert catalog.assets_visible(snap, bob, "ws_default", sales, "read") == {"all": False, "assets": [orders]}
    assert catalog.assets_visible(snap, bob, "ws_default", hr, "read") == {"all": False, "assets": []}


def test_unmatched_principals_are_listed_with_their_kind(dsn, conn):
    fake = _world(conn)
    cid = _connector(conn)
    assert sync_mod.sync(dsn, cid, http=fake, now=T0)["outcome"] == "ok"
    um = {u["principal"]: (u["kind"], u["grant_count"], u["reason"]) for u in cn.list_unmatched(conn, cid)}
    assert um == {"bob@x.com": ("user", 2, "no_external_id"), "carol@x.com": ("user", 1, "no_cc_principal"),
                  "app-123": ("service_principal", 1, "no_cc_principal")}


def test_unknown_privileges_give_nothing(dsn, conn):
    fake = _world(conn)
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert not [g for g in _grants(conn, cid) if g[1] == "main.sales.files"]
    assert ("analysts", "main.sales", "browse") not in _grants(conn, cid)  # CREATE TABLE / USE SCHEMA give nothing


def test_a_second_sync_changes_nothing(dsn, conn):
    fake = _world(conn)
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    v, e = _version(conn), _epoch(conn)
    before = cn.current_mirror(conn, cid)
    out = sync_mod.sync(dsn, cid, http=fake, now=T0 + 300)
    assert out["outcome"] == "ok" and out["withdrew"] is False
    assert _version(conn) == v and _epoch(conn) == e and cn.current_mirror(conn, cid) == before
    run = cn.list_runs(conn, cid)[0]
    assert run["outcome"] == "ok" and all(run[f"{a}_{b}"] == 0 for a in ("nodes", "grants", "labels")
                                          for b in ("added", "changed", "removed"))


def test_a_revoke_at_the_source_removes_the_grant_and_withdraws(dsn, conn):
    fake = _world(conn)
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    v, e = _version(conn), _epoch(conn)
    fake.revoke("schema", "main.sales", "analysts", "SELECT")
    out = sync_mod.sync(dsn, cid, http=fake, now=T0 + 300)
    assert out["outcome"] == "ok" and out["withdrew"] is True
    assert _grants(conn, cid) == EXPECTED_GRANTS - {("analysts", "main.sales.orders", "read"),
                                                    ("analysts", "main.sales.v_orders", "read")}
    assert _epoch(conn) > e and _version(conn) == v + 1
    assert cn.list_runs(conn, cid)[0]["grants_removed"] == 2


def test_a_lowered_grant_withdraws(dsn, conn):
    fake = _world(conn)
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    e = _epoch(conn)
    fake.revoke("table", "main.sales.orders", "alice@x.com", "SELECT")
    fake.add("table", "main.sales.orders", owner="alice@x.com", comment="Orders")  # owner: browse stays
    out = sync_mod.sync(dsn, cid, http=fake, now=T0 + 300)
    assert out["withdrew"] is True and _epoch(conn) > e
    assert ("p-alice", "main.sales.orders", "browse") in _grants(conn, cid)
    assert ("p-alice", "main.sales.orders", "read") not in _grants(conn, cid)


def test_a_securable_dropped_at_the_source_goes_with_its_grants(dsn, conn):
    fake = _world(conn)
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    e = _epoch(conn)
    fake.drop("table", "main.sales.orders")
    out = sync_mod.sync(dsn, cid, http=fake, now=T0 + 300)
    assert out["outcome"] == "ok" and out["withdrew"] is True and _epoch(conn) > e
    assert not [g for g in _grants(conn, cid) if g[1] == "main.sales.orders"]
    assert "main.sales.orders" not in {n["source_full_name"] for n in cn.current_mirror(conn, cid)["nodes"]}
    assert not conn.execute("SELECT 1 FROM cc_assets WHERE name = 'orders'").fetchone()


@pytest.mark.parametrize("fail", [("/schemas", 503, 2), ("/tables", "timeout", None), ("/volumes", "garbage", None),
                                  ("/permissions/table/", 500, None), ("/scim/v2/Users", 503, 2),
                                  ("/entity-tag-assignments/", 429, None)])
def test_a_failed_fetch_leaves_every_row_and_marks_stale(dsn, conn, fail):
    fake = _world(conn)
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    synced_at = cn.get_connector(conn, cid)["last_sync_at"]
    before, v, e = cn.current_mirror(conn, cid), _version(conn), _epoch(conn)
    unmatched = cn.list_unmatched(conn, cid)
    fake.revoke("schema", "main.sales", "analysts", "SELECT")
    fake.drop("table", "main.hr.people")
    fake.tag("table", "main.sales.v_orders", "new")
    fake.fail(*fail)
    out = sync_mod.sync(dsn, cid, http=fake, now=T0 + 300)
    code = {503: "http_503", 500: "http_500", 429: "http_429", "timeout": "timeout", "garbage": "malformed"}[fail[1]]
    assert out["outcome"] == "stale" and out["error_code"] == code
    assert cn.current_mirror(conn, cid) == before and _version(conn) == v and _epoch(conn) == e
    assert [(u["principal"], u["grant_count"]) for u in cn.list_unmatched(conn, cid)] == [
        (u["principal"], u["grant_count"]) for u in unmatched]
    c = cn.get_connector(conn, cid)
    assert c["status"] == "stale" and c["last_error_code"] == code and c["last_sync_at"] == synced_at
    run = cn.list_runs(conn, cid)[0]
    assert run["outcome"] == "stale" and run["error_code"] == code and run["grants_removed"] == 0


def test_a_503_on_page_two_of_a_first_sync_writes_nothing(dsn, conn):
    fake = _world(conn)
    cid = _connector(conn)
    fake.fail("/schemas", 503, page=2)
    v = _version(conn)
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert out["outcome"] == "stale" and out["error_code"] == "http_503"
    assert cn.current_mirror(conn, cid) == {"nodes": [], "grants": [], "labels": []} and _version(conn) == v
    assert cn.list_unmatched(conn, cid) == [] and cn.get_connector(conn, cid)["status"] == "stale"
    assert any(q.get("page_token") for m, p, q in fake.requests if p.endswith("/schemas"))  # it did page


def test_a_rejected_secret_is_an_error_and_writes_nothing(dsn, conn):
    fake = _world(conn)
    fake.client_secret = "another"
    cid = _connector(conn)
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert out["outcome"] == "error" and out["error_code"] == "auth_failed"
    c = cn.get_connector(conn, cid)
    assert c["status"] == "error" and c["last_error_code"] == "auth_failed"
    assert cn.current_mirror(conn, cid)["nodes"] == [] and cn.list_runs(conn, cid)[0]["outcome"] == "error"
    assert [p for _, p, _ in fake.requests] == ["/oidc/v1/token"]


def test_a_token_endpoint_outage_is_stale(dsn, conn):
    fake = _world(conn)
    fake.fail("/oidc/v1/token", 503)
    cid = _connector(conn)
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert out["outcome"] == "stale" and out["error_code"] == "token_http_503"


def test_an_unset_secret_is_an_error(dsn, conn, monkeypatch):
    fake = _world(conn)
    cid = _connector(conn)
    monkeypatch.delenv("CC_DBX_LAKE")
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert out["outcome"] == "error" and out["error_code"] == "no_secret" and fake.requests == []


def test_the_token_is_cached_until_a_minute_before_expiry(dsn, conn):
    fake = _world(conn)
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    sync_mod.sync(dsn, cid, http=fake, now=T0 + 3600 - 61)
    assert fake.tokens_issued == 1
    sync_mod.sync(dsn, cid, http=fake, now=T0 + 3600 - 59)
    assert fake.tokens_issued == 2


def test_an_api_401_drops_the_cached_token(dsn, conn):
    fake = _world(conn)
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    fake.tokens.clear()  # revoked at the source
    out = sync_mod.sync(dsn, cid, http=fake, now=T0 + 60)
    assert out["outcome"] == "stale" and out["error_code"] == "http_401"
    assert sync_mod.sync(dsn, cid, http=fake, now=T0 + 120)["outcome"] == "ok" and fake.tokens_issued == 2


def test_the_sync_only_reads_from_databricks(dsn, conn):
    fake = _world(conn)
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    allowed = ("/oidc/v1/token", "/api/2.0/preview/scim/v2/", "/api/2.1/unity-catalog/catalogs",
               "/api/2.1/unity-catalog/schemas", "/api/2.1/unity-catalog/tables", "/api/2.1/unity-catalog/volumes",
               "/api/2.1/unity-catalog/functions", "/api/2.1/unity-catalog/models",
               "/api/2.1/unity-catalog/permissions/", "/api/2.1/unity-catalog/entity-tag-assignments/")
    for method, path, _ in fake.requests:
        assert (method, path) == ("POST", "/oidc/v1/token") or method == "GET", (method, path)
        assert path.startswith(allowed), path
        assert "sql" not in path.lower() and "statement" not in path.lower()
    # permissions use Unity Catalog's types: a view is a table, a registered model a function
    perms = {p for _, p, _ in fake.requests if "/permissions/" in p}
    assert "/api/2.1/unity-catalog/permissions/table/main.sales.v_orders" in perms
    assert "/api/2.1/unity-catalog/permissions/function/main.sales.churn" in perms
    lists = {"/api/2.1/unity-catalog/" + w for w in ("catalogs", "schemas", "tables", "volumes", "functions", "models")}
    assert all(q.get("max_results") == "1000" for _, p, q in fake.requests if p in lists)
    assert {p for _, p, _ in fake.requests} >= lists


def test_a_securable_that_cannot_be_a_node_is_skipped_and_counted(dsn, conn):
    fake = _world(conn)
    fake.add("table", "main.sales.dup")                          # a table and a volume with one name
    fake.add("volume", "main.sales.dup")
    fake.grant("table", "main.sales.dup", "alice@x.com", "SELECT")
    fake.add("table", "main.ops." + "t" * 129)                   # a AQ asset name is at most 128 characters
    cid = _connector(conn)
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert out["outcome"] == "ok", out
    assert _grants(conn, cid) == EXPECTED_GRANTS
    names = {n["source_full_name"] for n in cn.current_mirror(conn, cid)["nodes"]}
    assert "main.sales.dup" not in names and len(names) == 9
    run = cn.list_runs(conn, cid)[0]
    assert run["nodes_skipped"] == 3 and run["notes"] == "duplicate_name=2,invalid_name=1"
    assert out["skipped"] == {"duplicate_name": 2, "invalid_name": 1}


def test_service_principals_match_by_application_id(dsn, conn):
    fake = _world(conn)
    _principal(conn, "etl-bot", "service_principal", "app-123")
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert {("etl-bot", s, "browse") for s in ("main.sales", "main.hr", "main.ops")} <= _grants(conn, cid)
    assert "app-123" not in {u["principal"] for u in cn.list_unmatched(conn, cid)}


def test_only_one_active_same_kind_principal_of_the_configured_provider_matches(dsn, conn):
    fake = _world(conn)
    _principal(conn, "carol-okta", "user", "oid-carol", source="okta")    # another provider: not a match
    fake.add_user("dave@x.com", "oid-dave")
    _principal(conn, "dave", "user", "oid-dave", status="disabled")
    fake.add_user("erin@x.com", "oid-erin")
    _principal(conn, "erin-group", "group", "oid-erin")                    # a user must match a AQ user
    for who in ("dave@x.com", "erin@x.com"):
        fake.grant("table", "main.sales.orders", who, "SELECT")
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert {g[0] for g in _grants(conn, cid)} == {"p-alice", "analysts"}
    um = {u["principal"]: u["reason"] for u in cn.list_unmatched(conn, cid)}
    assert (um["carol@x.com"], um["dave@x.com"], um["erin@x.com"]) == ("other_source", "disabled", "kind_mismatch")


def test_the_configured_provider_decides_which_principals_match(dsn, conn):
    fake = _world(conn)
    conn.execute("UPDATE cc_idp_settings SET provider_name = 'okta' WHERE org_id = 'org_default'")
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert _grants(conn, cid) == set()
    assert {u["reason"] for u in cn.list_unmatched(conn, cid) if u["principal"] in ("alice@x.com", "analysts")} == {
        "other_source"}


def test_inactive_users_and_service_principals_are_unmatched(dsn, conn):
    fake = _world(conn)
    fake.users[0]["active"] = False                       # alice's Databricks user
    fake.add_service_principal("app-999", active=False)
    _principal(conn, "bot", "service_principal", "app-999")
    fake.grant("table", "main.sales.orders", "app-999", "SELECT")
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert {g[0] for g in _grants(conn, cid)} == {"analysts"}
    um = {u["principal"]: u["reason"] for u in cn.list_unmatched(conn, cid)}
    assert um["alice@x.com"] == "inactive" and um["app-999"] == "inactive"
    assert all("active" in q.get("attributes", "") for _, p, q in fake.requests
               if p.endswith(("/Users", "/ServicePrincipals")))


def test_an_external_id_on_two_databricks_principals_matches_neither(dsn, conn):
    fake = _world(conn)
    fake.add_user("vgyuuk@h.quf", "oid-alice")             # a second user claims alice's object id
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert {g[0] for g in _grants(conn, cid)} == {"analysts"}
    assert {u["principal"]: u["reason"] for u in cn.list_unmatched(conn, cid)}["alice@x.com"] == "ambiguous"


def test_odd_principal_names_never_fail_the_sync(dsn, conn):
    fake = _world(conn)
    long, ctl = "l" * 300 + "@x.io", "evil" + chr(0) + "na" + chr(10) + "me"
    for who in (long, ctl):
        fake.grant("table", "main.sales.orders", who, "SELECT")
    cid = _connector(conn)
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert out["outcome"] == "ok", out
    names = {u["principal"] for u in cn.list_unmatched(conn, cid)}
    assert long[:255] in names and not [n for n in names if "evil" in n]


def test_too_many_securables_writes_nothing(dsn, conn, monkeypatch):
    fake = _world(conn)
    cid = _connector(conn)
    monkeypatch.setattr(sync_mod, "MAX_SECURABLES", 5)
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert out["outcome"] == "stale" and out["error_code"] == "too_large"
    assert cn.current_mirror(conn, cid)["nodes"] == []


def test_a_running_sync_makes_another_busy(dsn, conn):
    import psycopg
    fake = _world(conn)
    cid = _connector(conn)
    with psycopg.connect(dsn) as other:
        other.execute("SELECT pg_advisory_xact_lock(hashtext('cc_connector_sync'), hashtext(%s))", (cid,))
        assert sync_mod.sync(dsn, cid, http=fake, now=T0) == {"outcome": "busy"}
        other.rollback()
    assert fake.requests == [] and cn.list_runs(conn, cid) == []
    assert sync_mod.sync(dsn, cid, http=fake, now=T0)["outcome"] == "ok"


@pytest.mark.parametrize("fails", [True, False])
def test_a_connector_removed_during_its_sync_answers_not_found(dsn, conn, fails):
    """A delete waits for the sync (busy); a connector whose rows vanish underneath anyway ends as not_found, with
    no run recorded and no foreign-key error escaping, whether the fetch failed or the write found it gone."""
    import psycopg
    fake = _world(conn)
    cid = _connector(conn)
    if fails:
        fake.fail("/unity-catalog/catalogs", 503)
    removed = []

    def http(*a):
        if not removed:
            with psycopg.connect(dsn) as other:
                with pytest.raises(cn.ConnectorBusy):  # the running sync holds the connector
                    cn.delete_connector(other, cid)
                other.rollback()
                for sql in ("DELETE FROM cc_connector_runs WHERE connector_id = %s",
                            "DELETE FROM cc_connector_unmatched WHERE connector_id = %s",
                            "DELETE FROM cc_connector_nodes WHERE connector_id = %s",
                            "DELETE FROM cc_connectors WHERE connector_id = %s"):
                    other.execute(sql, (cid,))
                other.commit()
            removed.append(True)
        return fake(*a)

    assert sync_mod.sync(dsn, cid, http=http, now=T0) == {"outcome": "not_found"}
    assert conn.execute("SELECT count(*) FROM cc_connector_runs").fetchone()[0] == 0


def test_an_unknown_connector(dsn):
    assert sync_mod.sync(dsn, "dbx_000000000000", http=FakeDatabricks(HOST, "c", "s"), now=T0) == {
        "outcome": "not_found"}


def test_a_core_that_cannot_decide_writes_nothing(dsn, conn, monkeypatch):
    fake = _world(conn)
    cid = _connector(conn)
    monkeypatch.setattr(sync_mod.idp, "uc_translate_grants", lambda *a, **k: None)
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert out["outcome"] == "stale" and out["error_code"] == "translate_failed"
    assert cn.current_mirror(conn, cid)["nodes"] == []


def test_secrets_and_tokens_never_reach_logs_or_rows(dsn, conn, caplog):
    caplog.set_level(logging.DEBUG)
    fake = _world(conn)
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    fake.fail("/tables", 503)
    sync_mod.sync(dsn, cid, http=fake, now=T0 + 10)
    fake.clear_failures()
    fake.tokens.clear()
    sync_mod.sync(dsn, cid, http=fake, now=T0 + 20)
    fake.client_secret = "rotated"
    sync_mod.clear_token_cache()
    out = sync_mod.sync(dsn, cid, http=fake, now=T0 + 30)
    assert out["error_code"] == "auth_failed"
    assert fake.issued and caplog.records  # tokens were issued and the sync logged
    rows = repr([_rows(conn, t, cid) for t in ("cc_connectors", "cc_connector_runs", "cc_connector_unmatched",
                                                "cc_connector_nodes")]) + repr(out)
    for secret in [SECRET, *fake.issued]:
        assert secret not in caplog.text and secret not in rows


def test_a_failed_write_rolls_back_the_whole_mirror(dsn, conn, monkeypatch):
    fake = _world(conn)
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    before, v, e = cn.current_mirror(conn, cid), _version(conn), _epoch(conn)
    fake.revoke("schema", "main.sales", "analysts", "SELECT")

    def boom(*a, **k):
        raise RuntimeError("late failure")
    monkeypatch.setattr(sync_mod.cn, "replace_unmatched", boom)  # after apply_diff wrote and withdrew
    out = sync_mod.sync(dsn, cid, http=fake, now=T0 + 300)
    assert out["outcome"] == "stale" and out["error_code"] == "apply_failed"
    assert cn.current_mirror(conn, cid) == before and _version(conn) == v and _epoch(conn) == e
    assert cn.get_connector(conn, cid)["status"] == "stale"
    assert cn.list_runs(conn, cid)[0]["error_code"] == "apply_failed"


def test_permissions_are_paged(dsn, conn):
    fake = _world(conn)  # main.sales.orders has three grant entries; pages hold two
    cid = _connector(conn)
    sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert any(q.get("page_token") for _, p, q in fake.requests
               if p == "/api/2.1/unity-catalog/permissions/table/main.sales.orders")
    assert ("p-alice", "main.sales.orders", "read") in _grants(conn, cid)
    assert {u["principal"] for u in cn.list_unmatched(conn, cid)} >= {"bob@x.com", "carol@x.com"}


@pytest.mark.parametrize("status,error", [(400, "invalid_client"), (400, "unauthorized_client"), (401, None),
                                          (403, None)])
def test_a_rejected_client_is_an_error(dsn, conn, status, error):
    fake = _world(conn)
    fake.client_secret = "another"
    fake.bad_client = (status, error)
    cid = _connector(conn)
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert (out["outcome"], out["error_code"]) == ("error", "auth_failed")


def test_a_token_400_for_another_reason_is_stale(dsn, conn):
    fake = _world(conn)
    fake.client_secret = "another"
    fake.bad_client = (400, "invalid_scope")
    cid = _connector(conn)
    assert sync_mod.sync(dsn, cid, http=fake, now=T0)["error_code"] == "token_http_400"


def test_tags_unavailable_on_a_securable_give_no_labels_and_are_noted(dsn, conn):
    fake = _world(conn)
    fake.fail("/entity-tag-assignments/tables/main.sales.orders/", 404)
    cid = _connector(conn)
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert out["outcome"] == "ok"
    assert not [lab for lab in _labels(conn, cid) if lab[0] == "main.sales.orders"]
    assert _labels(conn, cid) == {lab for lab in EXPECTED_LABELS if lab[0] != "main.sales.orders"}
    assert _grants(conn, cid) == EXPECTED_GRANTS
    run = cn.list_runs(conn, cid)[0]
    assert run["notes"] == "tags_unavailable=1" and run["nodes_skipped"] == 0
    fake.clear_failures()
    fake.fail("/permissions/table/main.sales.orders", 404)  # a 404 anywhere else stays stale
    assert sync_mod.sync(dsn, cid, http=fake, now=T0 + 1)["error_code"] == "http_404"


def test_no_transaction_is_open_while_databricks_is_read_and_the_lock_is_released(dsn, conn):
    fake = _world(conn)
    cid = _connector(conn)
    open_txns = []

    def look(method, path):
        open_txns.append(conn.execute(
            """SELECT COUNT(*) FROM pg_stat_activity WHERE datname = current_database()
               AND state LIKE 'idle in transaction%%' AND pid <> pg_backend_pid()""").fetchone()[0])
    fake.on_request = look
    assert sync_mod.sync(dsn, cid, http=fake, now=T0)["outcome"] == "ok"
    assert open_txns and set(open_txns) == {0}
    assert conn.execute(sync_mod.TRY_LOCK_SQL, (cid,)).fetchone()[0] is True
    conn.execute(sync_mod.UNLOCK_SQL, (cid,))


def test_the_lock_is_released_after_a_failure(dsn, conn):
    fake = _world(conn)
    cid = _connector(conn)
    fake.fail("/schemas", 503)
    assert sync_mod.sync(dsn, cid, http=fake, now=T0)["outcome"] == "stale"
    assert conn.execute(sync_mod.TRY_LOCK_SQL, (cid,)).fetchone()[0] is True
    conn.execute(sync_mod.UNLOCK_SQL, (cid,))


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_a_sync_past_its_deadline_writes_nothing(dsn, conn, monkeypatch):
    fake = _world(conn)
    cid = _connector(conn)
    assert cn.update_connector(conn, cid, {"sync_deadline_s": 60})
    clock = _Clock()
    monkeypatch.setattr(sync_mod, "_clock", clock)

    def tick(method, path):
        clock.t += 5  # each call takes 5 s: well under the per-call limit, but the sync runs past 60 s
    fake.on_request = tick
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert (out["outcome"], out["error_code"]) == ("stale", "timeout")
    assert cn.current_mirror(conn, cid)["nodes"] == [] and len(fake.requests) <= 14


def test_one_slow_call_is_a_timeout(dsn, conn, monkeypatch):
    fake = _world(conn)
    cid = _connector(conn)
    clock = _Clock()
    monkeypatch.setattr(sync_mod, "_clock", clock)

    def slow(method, path):
        if path.endswith("/tables"):
            clock.t += sync_mod.HTTP_TIMEOUT_S + 1
    fake.on_request = slow
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert (out["outcome"], out["error_code"]) == ("stale", "timeout")
    assert cn.current_mirror(conn, cid)["nodes"] == []


@pytest.mark.parametrize("budget,value", [("MAX_REQUESTS", 6), ("MAX_HELD", 3)])
def test_request_and_held_row_budgets(dsn, conn, monkeypatch, budget, value):
    fake = _world(conn)
    cid = _connector(conn)
    monkeypatch.setattr(sync_mod, budget, value)
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert (out["outcome"], out["error_code"]) == ("stale", "too_large")
    assert cn.current_mirror(conn, cid)["nodes"] == []
    if budget == "MAX_REQUESTS":
        assert len(fake.requests) <= value


def test_an_unexpected_failure_is_recorded_as_internal(dsn, conn, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    fake = _world(conn)
    cid = _connector(conn)

    def boom(*a, **k):
        raise ValueError("detail that must not be logged")
    real = sync_mod.desired_state
    monkeypatch.setattr(sync_mod, "desired_state", boom)
    out = sync_mod.sync(dsn, cid, http=fake, now=T0)
    assert (out["outcome"], out["error_code"]) == ("stale", "internal")
    assert cn.list_runs(conn, cid)[0]["error_code"] == "internal" and cn.get_connector(conn, cid)["status"] == "stale"
    assert "ValueError" in caplog.text and "must not be logged" not in caplog.text
    monkeypatch.setattr(sync_mod, "desired_state", real)
    assert sync_mod.sync(dsn, cid, http=fake, now=T0)["outcome"] == "ok"  # the lock was released


def test_the_default_client_never_follows_a_redirect():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    seen = []

    class Target(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    target = HTTPServer(("127.0.0.1", 0), Target)

    class Redirect(Target):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/stolen")
            self.end_headers()

    origin = HTTPServer(("127.0.0.1", 0), Redirect)
    for srv in (target, origin):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        status, body = sync_mod.urllib_http("GET", f"http://127.0.0.1:{origin.server_port}/api",
                                            {"Authorization": "Bearer tok-SECRET"}, None, 5)
        assert status == 302 and body == b"" and seen == []
    finally:
        for srv in (target, origin):
            srv.shutdown()
            srv.server_close()


def _serve(handler):
    import threading
    from http.server import HTTPServer
    srv = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_the_real_client_reads_an_oauth_error_and_a_rejected_client_is_an_error(dsn, conn, caplog):
    from http.server import BaseHTTPRequestHandler
    caplog.set_level(logging.DEBUG)
    marker = "MARKER-body-7f3a"

    class Token(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = json.dumps({"error": "invalid_client", "error_description": marker}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = _serve(Token)
    try:
        cid = _connector(conn)
        # the store only accepts https hosts; point this one at the local server to use the real client
        conn.execute("UPDATE cc_connectors SET host = %s WHERE connector_id = %s",
                     (f"http://127.0.0.1:{srv.server_port}", cid))
        out = sync_mod.sync(dsn, cid, now=T0)
    finally:
        srv.shutdown()
        srv.server_close()
    assert (out["outcome"], out["error_code"]) == ("error", "auth_failed")
    assert cn.get_connector(conn, cid)["status"] == "error"
    rows = repr([_rows(conn, t, cid) for t in ("cc_connectors", "cc_connector_runs")]) + repr(out)
    assert marker not in caplog.text and marker not in rows and SECRET not in caplog.text


def test_the_real_client_reads_a_bounded_error_body():
    from http.server import BaseHTTPRequestHandler

    class Big(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"x" * 100_000
            self.send_response(503)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = _serve(Big)
    try:
        status, body = sync_mod.urllib_http("GET", f"http://127.0.0.1:{srv.server_port}/x", {}, None, 5)
    finally:
        srv.shutdown()
        srv.server_close()
    assert status == 503 and 0 < len(body) <= 4096


class _Pool:
    """A stand-in pool: hands out real connections and keeps them (a pool would reuse them)."""

    def __init__(self, dsn):
        self.dsn, self.conns = dsn, []

    @contextlib.contextmanager
    def connection(self):
        import psycopg
        c = psycopg.connect(self.dsn)
        self.conns.append(c)
        yield c


class _Store:
    def __init__(self, dsn):
        self._pool = _Pool(dsn)


@pytest.mark.parametrize("unlock", ["SELECT false WHERE %s::text IS NOT NULL", "SELECT no_such_function(%s)"])
def test_a_connection_whose_lock_cannot_be_released_is_discarded(dsn, conn, monkeypatch, unlock):
    fake = _world(conn)
    cid = _connector(conn)
    store_ = _Store(dsn)
    assert sync_mod.sync(store_, cid, http=fake, now=T0)["outcome"] == "ok"
    assert store_._pool.conns[0].closed is False  # released normally: the connection goes back
    monkeypatch.setattr(sync_mod, "UNLOCK_SQL", unlock)
    store2 = _Store(dsn)
    assert sync_mod.sync(store2, cid, http=fake, now=T0 + 1)["outcome"] == "ok"
    assert store2._pool.conns[0].closed  # the lock may still be held: the connection is discarded
    assert conn.execute(sync_mod.TRY_LOCK_SQL, (cid,)).fetchone()[0] is True
    conn.execute("SELECT pg_advisory_unlock(hashtext('cc_connector_sync'), hashtext(%s))", (cid,))
    for c in store_._pool.conns + store2._pool.conns:
        c.close()


def test_the_socket_timeout_is_bounded_by_the_sync_deadline(dsn, conn, monkeypatch):
    fake = _world(conn)
    cid = _connector(conn)
    assert cn.update_connector(conn, cid, {"sync_deadline_s": 60})
    clock = _Clock()
    monkeypatch.setattr(sync_mod, "_clock", clock)
    timeouts = []

    def http(method, url, headers, body, timeout):
        timeouts.append(timeout)
        clock.t += 7
        return fake(method, url, headers, body, timeout)
    sync_mod.sync(dsn, cid, http=http, now=T0)
    assert timeouts[0] == sync_mod.HTTP_TIMEOUT_S and min(timeouts) < sync_mod.HTTP_TIMEOUT_S
    assert all(0 < t <= sync_mod.HTTP_TIMEOUT_S for t in timeouts)


def test_removing_a_mirrored_schema_removes_the_grants_on_its_assets(dsn, conn):
    """A schema removed with its assets leaves no grant row on any of those assets, even one not listed itself."""
    fake = _world(conn)
    cid = _connector(conn)
    assert sync_mod.sync(dsn, cid, http=fake, now=T0)["outcome"] == "ok"
    ids = dict(conn.execute("SELECT source_full_name, node_id FROM cc_connector_nodes WHERE connector_id = %s",
                            (cid,)).fetchall())
    inside = [i for n, i in ids.items() if n.startswith("main.sales.")]
    count = "SELECT COUNT(*) FROM cc_catalog_grants WHERE scope_id = ANY(%s)"
    assert conn.execute(count, (inside,)).fetchone()[0] > 0
    cn._remove_nodes(conn, [(ids["main.sales"], "schema")])  # the schema alone: its assets go with it
    assert conn.execute(count, (inside,)).fetchone()[0] == 0
