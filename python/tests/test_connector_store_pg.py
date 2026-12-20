"""C3 R3 connector tables and store on a scratch Postgres database."""
import re
from datetime import datetime, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store, connector_store as cn, idp, idp_store as ids

pytestmark = requires_postgres
USERS = [("alice", "admin", True)]
HOST = "https://adb-1.azuredatabricks.net"


@pytest.fixture
def dsn():
    with scratch_dsn("cc_conn") as d:
        yield d


@pytest.fixture
def conn(dsn):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        yield c


def _epoch(c):
    return int(c.execute("SELECT epoch FROM cc_auth_meta WHERE id = 1").fetchone()[0])


def _version(c):
    return store.hierarchy_version(c)


def _make(c, name="Lakehouse", ref="env:CC_DBX_SECRET"):
    cid = cn.create_connector(c, name, HOST, "client-1", ref, "alice")
    c.commit()
    return cid


def _principal(c, pid):
    c.execute("INSERT INTO cc_principals (principal_id, kind) VALUES (%s, 'user') ON CONFLICT DO NOTHING", (pid,))


def _desired(nodes, grants=(), labels=()):
    return {"nodes": list(nodes), "grants": list(grants), "labels": list(labels)}


S = cn.node_shape("main.sales", "schema", "alice@x", "Sales")
T = cn.node_shape("main.sales.orders", "table", "bob@x", "orders table")
F = cn.node_shape("main.sales.fn", "function", "", "")


def _sync(c, cid, desired):
    out = cn.mirror(c, cid, desired)
    c.commit()
    return out


def _block() -> str:
    return store.CATALOG_SCHEMA_SQL.split("-- C3 R3 connectors", 1)[1].split("\n", 1)[1]


def test_the_block_is_additive_and_applying_twice_changes_nothing(conn):
    block = _block()
    # the block runs to the end of the schema, where later tracks append `ALTER TABLE .. ADD COLUMN IF NOT EXISTS` (additive)
    assert not re.search(r"\b(DROP|UPDATE|DELETE)\b", block, re.IGNORECASE)
    assert not re.search(r"\bALTER\b(?!\s+TABLE\s+\w+\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS)", block, re.IGNORECASE)
    for stmt in [s.strip() for s in block.split(";") if s.strip() and not s.strip().startswith("--")]:
        assert (stmt.upper().startswith(("CREATE TABLE IF NOT EXISTS", "CREATE INDEX IF NOT EXISTS"))
                or re.match(r"ALTER TABLE \w+ ADD COLUMN IF NOT EXISTS ", stmt, re.IGNORECASE)
                or (stmt.startswith("INSERT") and stmt.endswith("DO NOTHING"))), stmt
    count = "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = current_schema()"
    before = conn.execute(count).fetchone()
    store.ensure_schema(conn)
    conn.commit()
    assert conn.execute(count).fetchone() == before
    for t in ("cc_connectors", "cc_connector_nodes", "cc_node_labels", "cc_connector_unmatched", "cc_connector_runs"):
        assert conn.execute("SELECT to_regclass(%s)", (t,)).fetchone()[0] is not None


def test_create_makes_the_catalog_and_get_never_holds_a_secret(conn):
    v = _version(conn)
    cid = _make(conn)
    assert re.fullmatch(r"dbx_[0-9a-f]{12}", cid) and _version(conn) == v + 1
    c = cn.get_connector(conn, cid)
    assert c["catalog_id"] == "cat_src_" + cid and c["status"] == "never" and c["enabled"] is True
    assert c["client_secret_ref"] == "env:CC_DBX_SECRET" and c["sync_interval_s"] == 300
    assert conn.execute("SELECT name, org_id FROM cc_catalogs WHERE catalog_id = %s",
                        (c["catalog_id"],)).fetchone() == ("Lakehouse", "org_default")
    assert cn.connector_for_catalog(conn, c["catalog_id"]) == cid and cn.connector_for_catalog(conn, "cat_default") is None
    assert [x["connector_id"] for x in cn.list_connectors(conn)] == [cid]
    with pytest.raises(cn.ConnectorError):  # same name
        cn.create_connector(conn, "Lakehouse", HOST, "c", "env:CC_DBX_X", "alice")
    conn.rollback()


@pytest.mark.parametrize("host", ["http://adb.example", "adb.example", "https://", "https://u:p@adb.example",
                                  "https://adb.example/path", "https://adb.example?x=1", "ftp://adb.example", "",
                                  "https://adb.example:99999"])
def test_host_must_be_a_plain_https_url(conn, host):
    with pytest.raises(cn.ConnectorError):
        cn.create_connector(conn, "X", host, "c", "env:CC_DBX_X", "alice")
    conn.rollback()
    assert conn.execute("SELECT COUNT(*) FROM cc_connectors").fetchone()[0] == 0


def test_an_allowed_hosts_list_limits_create_and_update(conn, monkeypatch):
    monkeypatch.delenv("CC_CONNECTOR_ALLOWED_HOSTS", raising=False)
    cid = _make(conn)  # unset: any https host
    monkeypatch.setenv("CC_CONNECTOR_ALLOWED_HOSTS", " .azuredatabricks.net, .CLOUD.databricks.com ,no-dot.example")
    for host in ("https://evil.example", "https://azuredatabricks.net.evil.example", "https://no-dot.example",
                 "https://xazuredatabricks.net"):
        with pytest.raises(cn.ConnectorError):
            cn.create_connector(conn, "X", host, "c", "env:CC_DBX_X", "alice")
        conn.rollback()
        with pytest.raises(cn.ConnectorError):
            cn.update_connector(conn, cid, {"host": host})
        conn.rollback()
    assert cn.get_connector(conn, cid)["host"] == HOST
    assert cn.update_connector(conn, cid, {"host": "https://dbc-1.cloud.databricks.com"}) is True
    other = cn.create_connector(conn, "Other", "https://adb-2.azuredatabricks.net", "c", "env:CC_DBX_X", "alice")
    conn.commit()
    assert cn.get_connector(conn, other)["host"] == "https://adb-2.azuredatabricks.net"
    monkeypatch.setenv("CC_CONNECTOR_ALLOWED_HOSTS", "no-dot.example")  # no valid entry: nothing is allowed
    with pytest.raises(cn.ConnectorError):
        cn.update_connector(conn, cid, {"host": HOST})
    conn.rollback()


@pytest.mark.parametrize("ref", ["env:CC_OIDC_X", "env:CC_DBX_", "env:cc_dbx_x", "CC_DBX_X", "/etc/hosts", "", "file:/etc/hosts",
                                 "env:CC_DBX_" + "A" * 65])
def test_secret_ref_outside_the_rules_is_refused(conn, ref, monkeypatch, tmp_path):
    monkeypatch.setenv("CC_CONNECTOR_SECRETS_DIR", str(tmp_path))
    with pytest.raises(cn.ConnectorError):
        cn.create_connector(conn, "X", HOST, "c", ref, "alice")
    conn.rollback()


def test_secret_ref_files_stay_inside_the_secrets_dir_and_resolve(conn, monkeypatch, tmp_path):
    d = tmp_path / "s"
    d.mkdir()
    (d / "dbx").write_text("  s3cret\n", encoding="utf-8")
    (tmp_path / "outside").write_text("no", encoding="utf-8")
    monkeypatch.delenv("CC_CONNECTOR_SECRETS_DIR", raising=False)
    assert not cn.secret_ref_allowed("file:" + str(d / "dbx")) and cn.resolve_secret("file:" + str(d / "dbx")) is None
    monkeypatch.setenv("CC_CONNECTOR_SECRETS_DIR", str(d))
    assert cn.secret_ref_allowed("file:" + str(d / "dbx")) and cn.resolve_secret("file:" + str(d / "dbx")) == "s3cret"
    assert cn.resolve_secret("file:dbx") == "s3cret"
    assert not cn.secret_ref_allowed("file:" + str(d / ".." / "outside"))
    assert cn.resolve_secret("file:" + str(d / ".." / "outside")) is None
    assert cn.resolve_secret("file:" + str(d / "missing")) is None
    monkeypatch.setenv("CC_OIDC_SECRETS_DIR", str(tmp_path))  # the other rule's directory does not count
    assert not cn.secret_ref_allowed("file:" + str(tmp_path / "outside"))
    monkeypatch.setenv("CC_DBX_SECRET", "v1")
    monkeypatch.setenv("CC_OIDC_SECRET", "v2")
    assert cn.resolve_secret("env:CC_DBX_SECRET") == "v1" and cn.resolve_secret("env:CC_OIDC_SECRET") is None
    assert cn.resolve_secret("env:CC_DBX_UNSET_VAR") is None and cn.resolve_secret(None) is None
    assert ids.secret_ref_allowed("env:CC_OIDC_SECRET") and not ids.secret_ref_allowed("env:CC_DBX_SECRET")


def test_update_checks_each_setting_and_a_rename_follows_to_the_catalog(conn):
    cid = _make(conn)
    assert cn.update_connector(conn, cid, {"name": "Prod lake", "enabled": False, "sync_interval_s": 600,
                                           "host": HOST + "/"})
    c = cn.get_connector(conn, cid)
    assert (c["name"], c["enabled"], c["sync_interval_s"], c["host"]) == ("Prod lake", False, 600, HOST)
    assert conn.execute("SELECT name FROM cc_catalogs WHERE catalog_id = %s", (c["catalog_id"],)).fetchone()[0] == "Prod lake"
    for bad in ({"sync_interval_s": 59}, {"sync_interval_s": True}, {"enabled": "yes"}, {"host": "http://x"},
                {"client_secret_ref": "env:HOME"}, {"bogus": 1}, {"name": ""}):
        with pytest.raises(store.CatalogWriteError):  # ConnectorError is one; the name rule is the catalog's
            cn.update_connector(conn, cid, bad)
    assert cn.update_connector(conn, "dbx_000000000000", {"enabled": True}) is False


def test_apply_diff_adds_then_removes_everything_it_made(conn):
    cid = _make(conn)
    cat = cn.get_connector(conn, cid)["catalog_id"]
    _principal(conn, "p_ann")
    _principal(conn, "p_bob")
    conn.commit()
    v, e = _version(conn), _epoch(conn)
    want = _desired([S, T, F], [{"principal": "p_ann", "full_name": "main.sales", "privilege": "read"},
                                {"principal": "p_bob", "full_name": "main.sales.orders", "privilege": "browse"}],
                    [{"full_name": "main.sales.orders", "label": "pii"}])
    withdrew = _sync(conn, cid, want)
    assert _version(conn) == v + 1  # one bump for the whole sync
    assert withdrew is False and _epoch(conn) == e  # only adds; a function is a dataset, never a tool registration
    owner = "connector:" + cid
    ns = conn.execute("SELECT namespace_id, name, created_by FROM cc_namespaces WHERE catalog_id = %s", (cat,)).fetchall()
    assert [(n, b) for _, n, b in ns] == [("main.sales", owner)]
    assets = conn.execute("SELECT kind, name, description, created_by FROM cc_assets WHERE namespace_id = %s ORDER BY name",
                          (ns[0][0],)).fetchall()
    assert assets == [("dataset", "fn", "", owner), ("dataset", "orders", "orders table", owner)]
    assert conn.execute("SELECT principal, privilege, granted_by FROM cc_catalog_grants WHERE principal LIKE 'p\\_%' ORDER BY principal"
                        ).fetchall() == [("p_ann", "read", owner), ("p_bob", "browse", owner)]
    assert conn.execute("SELECT label, source FROM cc_node_labels").fetchall() == [("pii", owner)]
    assert cn.current_mirror(conn, cid) == {"nodes": sorted([S, T, F], key=lambda n: n["source_full_name"]),
                                            "grants": want["grants"], "labels": want["labels"]}
    # a second identical sync changes nothing: no bump, no withdraw
    v, e = _version(conn), _epoch(conn)
    assert _sync(conn, cid, want) is False and _version(conn) == v and _epoch(conn) == e
    # changed owner and comment, a lowered grant, a new label
    t2 = cn.node_shape("main.sales.orders", "table", "carol@x", "new text")
    want2 = _desired([S, t2, F], [{"principal": "p_ann", "full_name": "main.sales", "privilege": "browse"},
                                  {"principal": "p_bob", "full_name": "main.sales.orders", "privilege": "read"}],
                     [{"full_name": "main.sales.orders", "label": "pii"}, {"full_name": "main.sales", "label": "gold"}])
    assert _sync(conn, cid, want2) is True and _epoch(conn) == e + 1 and _version(conn) == v + 1
    assert conn.execute("SELECT description FROM cc_assets WHERE name = 'orders'").fetchone()[0] == "new text"
    assert conn.execute("SELECT owner FROM cc_connector_nodes WHERE source_full_name = 'main.sales.orders'").fetchone()[0] == "carol@x"
    assert cn.current_mirror(conn, cid)["grants"] == want2["grants"]
    # raising a grant does not withdraw
    e = _epoch(conn)
    want3 = _desired(want2["nodes"], [{"principal": "p_ann", "full_name": "main.sales", "privilege": "read"},
                                      want2["grants"][1]], want2["labels"])
    assert _sync(conn, cid, want3) is False and _epoch(conn) == e
    # removing a node takes its asset, grants and labels, and withdraws
    want4 = _desired([S, F], [want3["grants"][0]], [{"full_name": "main.sales", "label": "gold"}])
    assert _sync(conn, cid, want4) is True and _epoch(conn) == e + 1
    assert conn.execute("SELECT COUNT(*) FROM cc_assets WHERE name = 'orders'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM cc_catalog_grants WHERE principal = 'p_bob'").fetchone()[0] == 0
    # removing everything empties the catalog but not the catalog itself
    assert _sync(conn, cid, _desired([])) is True
    assert conn.execute("SELECT COUNT(*) FROM cc_namespaces WHERE catalog_id = %s", (cat,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM cc_catalog_grants WHERE principal LIKE 'p\\_%'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM cc_catalogs WHERE catalog_id = %s", (cat,)).fetchone()[0] == 1
    assert cn.current_mirror(conn, cid) == {"nodes": [], "grants": [], "labels": []}


def test_a_revoked_grant_withdraws_access(conn):
    cid = _make(conn)
    _principal(conn, "p_ann")
    conn.commit()
    g = {"principal": "p_ann", "full_name": "main.sales", "privilege": "read"}
    _sync(conn, cid, _desired([S], [g]))
    e = _epoch(conn)
    assert _sync(conn, cid, _desired([S])) is True and _epoch(conn) == e + 1


def test_a_hand_made_grant_elsewhere_is_untouched(conn):
    cid = _make(conn)
    other = store.create_catalog(conn, "Hand made", "alice")
    ns = store.create_namespace(conn, other, "hand", "alice")
    _principal(conn, "p_ann")
    store.set_grant(conn, "p_ann", ns, "read", "alice")
    store.set_grant(conn, "p_ann", "cat_default", "browse", "alice")
    conn.commit()
    g = {"principal": "p_ann", "full_name": "main.sales", "privilege": "read"}
    _sync(conn, cid, _desired([S], [g]))
    _sync(conn, cid, _desired([]))
    assert conn.execute("SELECT scope_id, privilege, granted_by FROM cc_catalog_grants WHERE principal = 'p_ann' ORDER BY scope_id"
                        ).fetchall() == [("cat_default", "browse", "alice"), (ns, "read", "alice")]
    cn.delete_connector(conn, cid)
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM cc_catalog_grants WHERE principal = 'p_ann'").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM cc_namespaces WHERE namespace_id = %s", (ns,)).fetchone()[0] == 1


def test_a_hand_grant_on_a_mirrored_node_is_not_removed_by_a_connector_removal(conn):
    cid = _make(conn)
    _principal(conn, "p_ann")
    conn.commit()
    _sync(conn, cid, _desired([S, T]))
    asset = conn.execute("SELECT node_id FROM cc_connector_nodes WHERE source_full_name = 'main.sales.orders'").fetchone()[0]
    with pytest.raises(store.ConnectorOwned):  # a hand edit is refused (Task 4) ...
        store.set_grant(conn, "p_ann", asset, "read", "alice")
    conn.rollback()
    conn.execute("""INSERT INTO cc_catalog_grants (principal, scope_id, privilege, granted_by)
                    VALUES ('p_ann', %s, 'read', 'alice')""", (asset,))  # ... so plant one under the guard
    conn.commit()
    assert cn.current_mirror(conn, cid)["grants"] == []  # not the connector's
    diff = {"add": {"nodes": [], "grants": [], "labels": []}, "change": {"nodes": [], "grants": [], "labels": []},
            "remove": {"nodes": [], "grants": [{"principal": "p_ann", "full_name": "main.sales.orders",
                                                 "privilege": "read"}], "labels": []}, "withdraw": True}
    cn.apply_diff(conn, cid, diff)
    assert conn.execute("SELECT granted_by FROM cc_catalog_grants WHERE principal = 'p_ann'").fetchall() == [("alice",)]


def test_a_grant_or_label_on_an_unknown_node_refuses_the_whole_apply(conn):
    cid = _make(conn)
    _principal(conn, "p_ann")
    conn.commit()
    v = _version(conn)
    for bad in (_desired([S], [{"principal": "p_ann", "full_name": "main", "privilege": "read"}]),
                _desired([S], [], [{"full_name": "main.other", "label": "x"}])):
        with pytest.raises(cn.ConnectorError, match="unknown_node"):
            cn.mirror(conn, cid, bad)
        conn.rollback()
    assert _version(conn) == v and cn.current_mirror(conn, cid)["nodes"] == []
    with pytest.raises(cn.ConnectorError):  # an asset with no schema node
        cn.mirror(conn, cid, _desired([T]))
    conn.rollback()
    with pytest.raises(cn.ConnectorError):  # more than browse or read
        cn.apply_diff(conn, cid, {"add": {"nodes": [S], "grants": [{"principal": "p_ann", "full_name": "main.sales",
                                                                    "privilege": "manage"}], "labels": []},
                                  "change": {"nodes": [], "grants": [], "labels": []},
                                  "remove": {"nodes": [], "grants": [], "labels": []}, "withdraw": False})
    conn.rollback()
    with pytest.raises(cn.ConnectorError):
        cn.apply_diff(conn, cid, {"add": {}})
    with pytest.raises(cn.ConnectorError):
        cn.apply_diff(conn, "dbx_000000000000", {})
    conn.rollback()


def test_node_shape_refuses_what_the_mirror_cannot_hold():
    for args in (("main", "catalog"), ("main.sales", "table"), ("main.sales.t", "schema"), ("a..b", "table"),
                 ("a.b.c", "weird"), ("", "schema"), (None, "schema"), ("a.b.c\n", "table")):
        with pytest.raises(cn.ConnectorError):
            cn.node_shape(*args)
    n = cn.node_shape("a.b", "schema", None, "x" * 900)
    assert set(n) == set(cn.NODE_KEYS) and n["owner"] == "" and len(n["comment"]) == 500


def test_a_function_that_becomes_a_table_keeps_its_node_and_grants(conn):
    cid = _make(conn)
    _principal(conn, "p_ann")
    conn.commit()
    g = {"principal": "p_ann", "full_name": "main.sales.fn", "privilege": "browse"}
    _sync(conn, cid, _desired([S, F], [g], [{"full_name": "main.sales.fn", "label": "x"}]))
    old = conn.execute("SELECT node_id FROM cc_connector_nodes WHERE source_full_name = 'main.sales.fn'").fetchone()[0]
    as_table = cn.node_shape("main.sales.fn", "table", "", "")
    _sync(conn, cid, _desired([S, as_table], [g], [{"full_name": "main.sales.fn", "label": "x"}]))
    new = conn.execute("SELECT node_id FROM cc_connector_nodes WHERE source_full_name = 'main.sales.fn'").fetchone()[0]
    assert new == old  # both are `dataset` assets: the node stays
    assert conn.execute("SELECT kind FROM cc_assets WHERE asset_id = %s", (new,)).fetchone() == ("dataset",)
    assert cn.current_mirror(conn, cid)["grants"] == [g] and len(cn.current_mirror(conn, cid)["labels"]) == 1
    assert [n["source_type"] for n in cn.current_mirror(conn, cid)["nodes"]] == ["schema", "table"]
    v = _version(conn)  # the stored type moved too: the same desired state again changes nothing
    assert _sync(conn, cid, _desired([S, as_table], [g], [{"full_name": "main.sales.fn", "label": "x"}])) is False
    assert _version(conn) == v


def test_delete_removes_everything_the_connector_made_and_withdraws(conn):
    cid = _make(conn)
    cat = cn.get_connector(conn, cid)["catalog_id"]
    _principal(conn, "p_ann")
    store.set_grant(conn, "p_ann", "cat_default", "browse", "alice")
    ws = conn.execute("SELECT workspace_id FROM cc_workspaces LIMIT 1").fetchone()[0]
    conn.execute("INSERT INTO cc_workspace_bindings (workspace_id, catalog_id, bound_by) VALUES (%s, %s, 'alice')", (ws, cat))
    conn.commit()
    _sync(conn, cid, _desired([S, T], [{"principal": "p_ann", "full_name": "main.sales", "privilege": "read"}],
                              [{"full_name": "main.sales.orders", "label": "pii"}]))
    cn.record_run(conn, cid, datetime.now(timezone.utc), "ok")
    cn.replace_unmatched(conn, cid, [{"principal": "someone", "grant_count": 2}])
    conn.commit()
    v, e = _version(conn), _epoch(conn)
    assert cn.delete_connector(conn, cid) is True
    conn.commit()
    assert _version(conn) == v + 1 and _epoch(conn) == e + 1
    assert cn.get_connector(conn, cid) is None and cn.delete_connector(conn, cid) is False
    for q in ("SELECT COUNT(*) FROM cc_connector_nodes", "SELECT COUNT(*) FROM cc_node_labels",
              "SELECT COUNT(*) FROM cc_connector_runs", "SELECT COUNT(*) FROM cc_connector_unmatched",
              "SELECT COUNT(*) FROM cc_assets WHERE created_by LIKE 'connector:%'",
              "SELECT COUNT(*) FROM cc_namespaces WHERE created_by LIKE 'connector:%'",
              "SELECT COUNT(*) FROM cc_catalogs WHERE catalog_id LIKE 'cat_src_%'",
              "SELECT COUNT(*) FROM cc_workspace_bindings WHERE catalog_id LIKE 'cat_src_%'",
              "SELECT COUNT(*) FROM cc_catalog_grants WHERE granted_by LIKE 'connector:%'"):
        assert conn.execute(q).fetchone()[0] == 0, q
    assert conn.execute("SELECT COUNT(*) FROM cc_catalog_grants WHERE principal = 'p_ann'").fetchone()[0] == 1


def test_runs_status_and_unmatched(conn):
    cid = _make(conn)
    t0 = datetime.now(timezone.utc)
    r1 = cn.record_run(conn, cid, t0, "ok", counts={"nodes_added": 3, "grants_removed": 1, "ignored": 9})
    r2 = cn.record_run(conn, cid, t0, "stale", "http_503" + "x" * 80)
    runs = cn.list_runs(conn, cid)
    assert [r["run_id"] for r in runs] == [r2, r1] and runs[1]["nodes_added"] == 3 and runs[1]["grants_removed"] == 1
    assert runs[0]["outcome"] == "stale" and len(runs[0]["error_code"]) == 64
    with pytest.raises(cn.ConnectorError):
        cn.record_run(conn, cid, t0, "weird")
    conn.rollback()
    assert cn.set_status(conn, cid, "stale", "http_503") and cn.get_connector(conn, cid)["status"] == "stale"
    c = cn.get_connector(conn, cid)
    assert c["last_error_code"] == "http_503" and c["last_sync_at"] is None
    assert cn.set_status(conn, cid, "ok")
    c = cn.get_connector(conn, cid)
    assert c["status"] == "ok" and c["last_error_code"] is None and c["last_sync_at"]
    assert cn.set_status(conn, cid, "error", "auth_failed")
    assert cn.get_connector(conn, cid)["last_sync_at"] == c["last_sync_at"]  # the last good sync stays
    with pytest.raises(cn.ConnectorError):
        cn.set_status(conn, cid, "bogus")
    assert cn.set_status(conn, "dbx_000000000000", "ok") is False
    conn.rollback()
    long = "u" * 400
    assert cn.replace_unmatched(conn, cid, [{"principal": long, "grant_count": 1, "kind": "group"},
                                             {"principal": "a@x", "grant_count": 4}]) == 2
    got = cn.list_unmatched(conn, cid)
    assert [(u["principal"], u["kind"], u["grant_count"]) for u in got] == [("a@x", "user", 4), (long[:255], "group", 1)]
    assert cn.replace_unmatched(conn, cid, []) == 0 and cn.list_unmatched(conn, cid) == []
    with pytest.raises(cn.ConnectorError):
        cn.replace_unmatched(conn, cid, [{"principal": "a", "kind": "robot"}])
    conn.rollback()


def test_run_history_is_trimmed(conn, monkeypatch):
    monkeypatch.setattr(cn, "RUN_HISTORY", 3)
    cid = _make(conn)
    ids_ = [cn.record_run(conn, cid, datetime.now(timezone.utc), "ok") for _ in range(5)]
    assert [r["run_id"] for r in cn.list_runs(conn, cid)] == ids_[:1:-1]


def test_mirror_returns_none_when_the_core_cannot_decide(conn):
    cid = _make(conn)
    v = _version(conn)
    dup = _desired([S, S])  # a duplicate key: the core refuses
    assert idp.mirror_diff(cn.current_mirror(conn, cid), dup) is None
    assert cn.mirror(conn, cid, dup) is None and _version(conn) == v


def test_the_sync_deadline_setting_is_60_to_7200_seconds(conn):
    cid = _make(conn)
    assert cn.get_connector(conn, cid)["sync_deadline_s"] == 1800
    assert cn.update_connector(conn, cid, {"sync_deadline_s": 7200})
    assert cn.get_connector(conn, cid)["sync_deadline_s"] == 7200
    for bad in (59, 7201, True, "600"):
        with pytest.raises(cn.ConnectorError):
            cn.update_connector(conn, cid, {"sync_deadline_s": bad})


def test_runs_keep_skips_and_notes_and_unmatched_keep_a_reason(conn):
    cid = _make(conn)
    t0 = datetime.now(timezone.utc)
    cn.record_run(conn, cid, t0, "ok", skip_reasons={"tool_name": 1, "duplicate_name": 2},
                  notes={"tags_unavailable": 3, "zero": 0})
    run = cn.list_runs(conn, cid)[0]
    assert run["nodes_skipped"] == 3 and run["notes"] == "duplicate_name=2,tags_unavailable=3,tool_name=1"
    assert cn.replace_unmatched(conn, cid, [{"principal": "a@x", "grant_count": 1, "reason": "inactive"},
                                             {"principal": "b@x", "grant_count": 1}]) == 2
    assert [(u["principal"], u["reason"]) for u in cn.list_unmatched(conn, cid)] == [("a@x", "inactive"), ("b@x", "")]
    with pytest.raises(cn.ConnectorError):
        cn.replace_unmatched(conn, cid, [{"principal": "a", "reason": "x" * 40}])
    conn.rollback()
