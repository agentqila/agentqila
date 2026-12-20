"""The R2 slice 1 store on a scratch Postgres database (never ccdb): the additive R2 DDL, the one-time migration
(spec 4.4), writes that withdraw access (epoch bump + NOTIFY cc_auth in the same transaction), tokens stored only as
hashes, and the fact reads the token check and the snapshot use."""
from __future__ import annotations

import re

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog, catalog_store as store, workspace_store as ws

pytestmark = requires_postgres

USERS = [("alice", "admin", True), ("bob", "viewer", True), ("carol", "operator", False)]
R1_TABLES = ("cc_catalog_meta", "cc_organizations", "cc_catalogs", "cc_namespaces", "cc_assets", "cc_catalog_grants",
             "cc_run_namespaces", "cc_namespace_budgets", "cc_runs")


def _r1_sql() -> str:
    return store.CATALOG_SCHEMA_SQL.split("-- R2 slice 1", 1)[0]


def _r2_sql() -> str:
    return store.CATALOG_SCHEMA_SQL.split("-- R2 slice 1", 1)[1]


def _columns(c, tables=None) -> list:
    rows = c.execute("""SELECT table_name, column_name, data_type, is_nullable, column_default
                        FROM information_schema.columns WHERE table_schema = current_schema()
                        ORDER BY table_name, ordinal_position""").fetchall()
    return [r for r in rows if tables is None or r[0] in tables]


@pytest.fixture
def dsn():
    with scratch_dsn("cc_ws") as d:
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


def _epoch(c) -> int:
    return int(c.execute("SELECT epoch FROM cc_auth_meta WHERE id = 1").fetchone()[0])


def test_the_r2_block_has_no_alter_and_applying_twice_changes_nothing(conn):
    assert "-- R2 slice 1" in store.CATALOG_SCHEMA_SQL
    # Later slices (sealed principal copies, A2A federation) add a column to a table the R2 block itself creates, with
    # ADD COLUMN IF NOT EXISTS: idempotent, and never a table that existed before R2 (test_existing_r1_tables_are_not_altered
    # proves the R1 tables are untouched). Any other ALTER, or one on a table not created in this DDL, still fails here.
    add_col = r"\bALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\b"
    for sql in (_r2_sql(), store.CATALOG_SCHEMA_SQL):
        for table in re.findall(add_col, sql, re.IGNORECASE):
            assert table not in R1_TABLES and f"CREATE TABLE IF NOT EXISTS {table} " in _r2_sql(), table
        assert not re.search(r"\bALTER\b", re.sub(add_col, "", sql, flags=re.IGNORECASE), re.IGNORECASE)
    before = _columns(conn)
    seeds = conn.execute("SELECT (SELECT COUNT(*) FROM cc_auth_meta), "
                         "(SELECT COUNT(*) FROM cc_org_settings)").fetchone()
    store.ensure_schema(conn)
    assert store.apply_r2_migration(conn, USERS) is False
    conn.commit()
    assert _columns(conn) == before
    assert seeds == (1, 1)
    assert conn.execute("SELECT (SELECT COUNT(*) FROM cc_auth_meta), "
                        "(SELECT COUNT(*) FROM cc_org_settings)").fetchone() == seeds


def test_existing_r1_tables_are_not_altered(dsn):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        c.execute(_r1_sql())
        c.commit()
        r1 = _columns(c, R1_TABLES)
        assert {r[0] for r in r1} == set(R1_TABLES)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        assert _columns(c, R1_TABLES) == r1


def test_the_migration_seeds_exactly_4_4_and_is_idempotent(dsn):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        fin = store.create_catalog(c, "Finance", "admin")  # an R1 catalog that exists before the upgrade
        store.set_grant(c, "bob", fin, "read", "admin")
        c.commit()
        version = store.hierarchy_version(c)
        assert store.apply_r2_migration(c, USERS) is True
        c.commit()
        assert c.execute("SELECT workspace_id, org_id, name, runs_schema_id, status FROM cc_workspaces").fetchall() \
            == [("ws_default", "org_default", "Default", "ns_default", "active")]
        assert sorted(c.execute("SELECT catalog_id, access FROM cc_workspace_bindings").fetchall()) == \
            sorted([("cat_default", "read_write"), ("cat_legacy", "read_write"), (fin, "read_write")])
        assert sorted(c.execute("SELECT principal_id, kind, status FROM cc_principals").fetchall()) == \
            [("alice", "user", "active"), ("bob", "user", "active"), ("carol", "user", "disabled")]
        assert sorted(c.execute("SELECT principal_id, ws_role FROM cc_workspace_members "
                                "WHERE workspace_id = 'ws_default'").fetchall()) == \
            [("alice", "operator"), ("bob", "operator"), ("carol", "operator")]
        assert c.execute("SELECT org_id, unattributed_requests, allow_client_provider_keys, token_default_days, "
                         "token_max_days FROM cc_org_settings").fetchall() == \
            [("org_default", "refuse", False, 90, 365)]
        assert c.execute("SELECT id, epoch FROM cc_auth_meta").fetchall() == [(1, 1)]
        assert c.execute("SELECT name FROM cc_schema_migrations").fetchall() == [("c3_r2s1_seed",)]
        assert store.hierarchy_version(c) == version + 1
        assert store.grants_for(c, "bob") == [{"scope": fin, "privilege": "read"}]  # R1 grants untouched

        # Again: nothing changes; a catalog created after the upgrade is bound only where the creator says.
        later = store.create_catalog(c, "Later", "admin")
        snapshot = [c.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall()
                    for t in ("cc_workspaces", "cc_principals", "cc_workspace_members", "cc_org_settings",
                              "cc_auth_meta")]
        assert store.apply_r2_migration(c, USERS + [("dave", "viewer", True)]) is False
        c.commit()
        assert [c.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall()
                for t in ("cc_workspaces", "cc_principals", "cc_workspace_members", "cc_org_settings",
                          "cc_auth_meta")] == snapshot
        assert later not in [r[0] for r in c.execute("SELECT catalog_id FROM cc_workspace_bindings").fetchall()]

        # The snapshot accepts what the store reads.
        workspaces, bindings = ws.read_workspaces(c)
        _, nodes = store.read_nodes(c)
        snap = catalog.snapshot("shared", nodes, store.hierarchy_version(c), workspaces, bindings)
        who = catalog.principal2("bob", "viewer", **{k: v for k, v in ws.principal_facts(c, "bob").items()
                                                      if k in ("kind", "groups", "grants", "memberships")})
        assert [w["id"] for w in catalog.workspaces(snap, who)] == ["ws_default"]


def test_every_withdrawing_write_bumps_the_epoch_and_notifies(conn, dsn):
    import psycopg
    wid = ws.create_workspace(conn, "Payments", "", [{"catalog": "cat_default", "access": "read_write"}],
                              "ns_default", ["bob"], ["alice"], False, "alice")
    gid = ws.create_group(conn, "Support", "alice")
    ws.add_group_member(conn, gid, "bob", "alice")
    ws.set_member(conn, wid, gid, "user", "alice")
    tok = ws.create_token(conn, wid, "bob", "laptop", 30, None, actor="bob")
    conn.commit()
    with psycopg.connect(dsn, autocommit=True) as listener:
        listener.execute("LISTEN cc_auth")
        writes = [
            ("revoke", lambda: ws.revoke_token(conn, tok["token_id"], "alice", "lost")),
            ("member removal", lambda: ws.remove_member(conn, wid, gid, "alice")),
            ("group-member removal", lambda: ws.remove_group_member(conn, gid, "bob", "alice")),
            ("disable", lambda: ws.set_principal_status(conn, "bob", "disabled", "alice")),
            ("archive", lambda: ws.update_workspace(conn, wid, "alice", status="archived")),
            ("unbind", lambda: ws.remove_binding(conn, wid, "cat_legacy", "alice")),
            ("settings tighten", lambda: ws.put_settings(conn, {"allow_client_provider_keys": True}, "alice")),
            ("settings tighten", lambda: ws.put_settings(conn, {"allow_client_provider_keys": False}, "alice")),
        ]
        ws.set_binding(conn, wid, "cat_legacy", "read_only", "alice")
        conn.commit()
        for label, write in writes:
            epoch = _epoch(conn)
            conn.commit()
            assert write(), label
            conn.commit()
            got = [n for n in listener.notifies(timeout=2.0, stop_after=1)]
            assert [(n.channel, n.payload) for n in got] == [("cc_auth", str(epoch + 1))], label
            assert _epoch(conn) == epoch + 1, label
            assert list(listener.notifies(timeout=0.2)) == [], label  # exactly one per write


def test_a_rolled_back_withdrawal_neither_bumps_nor_notifies(conn, dsn):
    import psycopg
    tok = ws.create_token(conn, "ws_default", "bob", "t", 7, None, actor="bob")
    conn.commit()
    epoch = _epoch(conn)
    conn.commit()
    with psycopg.connect(dsn, autocommit=True) as listener:
        listener.execute("LISTEN cc_auth")
        ws.revoke_token(conn, tok["token_id"], "alice", "x")
        conn.rollback()
        assert list(listener.notifies(timeout=0.5)) == []
    assert _epoch(conn) == epoch


def test_create_token_returns_the_secret_once_and_stores_only_the_hash(conn):
    tok = ws.create_token(conn, "ws_default", "bob", "laptop", None, None, actor="bob")
    conn.commit()
    assert tok["token"].startswith("ccwt_" + tok["token_id"] + "_") and len(tok["token"]) == 65
    secret = tok["token"].split("_", 2)[2]
    rows = conn.execute("SELECT * FROM cc_workspace_tokens").fetchall()
    assert len(rows) == 1
    dumped = repr(rows)
    assert secret not in dumped and tok["token"] not in dumped
    assert catalog.token_hash(tok["token"]) in dumped
    listed = ws.list_tokens(conn, "ws_default")
    assert [t["token_id"] for t in listed] == [tok["token_id"]]
    assert "token" not in listed[0] and secret not in repr(listed)
    assert listed[0]["prefix"] == "ccwt_" + tok["token_id"]
    # expires_days defaults to token_default_days and is capped by token_max_days
    days = conn.execute("SELECT EXTRACT(EPOCH FROM expires_at - created_at) / 86400 FROM cc_workspace_tokens"
                        ).fetchone()[0]
    assert round(float(days)) == 90
    with pytest.raises(ws.WorkspaceWriteError):
        ws.create_token(conn, "ws_default", "bob", "too long", 366, None, actor="bob")
    conn.rollback()
    with pytest.raises(ws.WorkspaceWriteError):
        ws.create_token(conn, "ws_default", "bob", "zero", 0, None, actor="bob")
    conn.rollback()
    with pytest.raises(ws.WorkspaceWriteError):
        ws.create_token(conn, "ws_missing", "bob", "x", 7, None, actor="bob")
    conn.rollback()


def test_twenty_one_active_tokens_are_refused(conn):
    for i in range(20):
        ws.create_token(conn, "ws_default", "bob", f"t{i}", 7, None, actor="bob")
    conn.commit()
    with pytest.raises(ws.WorkspaceWriteError) as e:
        ws.create_token(conn, "ws_default", "bob", "t20", 7, None, actor="bob")
    assert str(e.value) == "at most 20 active tokens per person per workspace"
    conn.rollback()
    ws.create_token(conn, "ws_default", "alice", "other person", 7, None, actor="alice")  # per principal
    first = ws.list_tokens(conn, "ws_default", "bob")[0]["token_id"]
    assert ws.revoke_token(conn, first, "bob", "rotated") is True
    assert ws.revoke_token(conn, first, "bob", "rotated") is False  # already revoked
    ws.create_token(conn, "ws_default", "bob", "after revoke", 7, None, actor="bob")
    conn.commit()


def test_token_facts_include_group_memberships(conn):
    wid = ws.create_workspace(conn, "Payments", "desc", [{"catalog": "cat_default"}], None, [], [], False, "alice")
    gid = ws.create_group(conn, "Payments team", "alice")
    ws.add_group_member(conn, gid, "bob", "alice")
    ws.set_member(conn, wid, gid, "admin", "alice")
    ws.set_member(conn, wid, "bob", "user", "alice")
    tok = ws.create_token(conn, wid, "bob", "t", 7, None, actor="bob")
    conn.commit()
    got = ws.token_facts(conn, tok["token_id"])
    conn.commit()
    assert got["principal"] == "bob"
    facts = got["facts"]
    assert set(facts) == {"hash", "workspace", "expires_at", "revoked", "principal_status", "workspace_status",
                          "memberships"}
    assert facts["hash"] == catalog.token_hash(tok["token"]) and facts["workspace"] == wid
    assert facts["revoked"] is False and facts["principal_status"] == "active" and facts["workspace_status"] == "active"
    assert sorted(facts["memberships"], key=lambda m: str(m["via"])) == [
        {"workspace": wid, "ws_role": "operator", "via": None}, {"workspace": wid, "ws_role": "admin", "via": gid}]
    import time
    assert catalog.token_check(tok["token"], facts, int(time.time()))["allowed"] is True

    # Through the group only: still a member; the other workspace's membership is not part of the facts.
    ws.remove_member(conn, wid, "bob", "alice")
    conn.commit()
    facts = ws.token_facts(conn, tok["token_id"])["facts"]
    conn.commit()
    assert facts["memberships"] == [{"workspace": wid, "ws_role": "admin", "via": gid}]
    assert catalog.token_check(tok["token"], facts, int(time.time()))["allowed"] is True
    ws.remove_group_member(conn, gid, "bob", "alice")
    conn.commit()
    facts = ws.token_facts(conn, tok["token_id"])["facts"]
    conn.commit()
    assert facts["memberships"] == []
    assert catalog.token_check(tok["token"], facts, int(time.time()))["reason"] == "not_member"
    assert ws.token_facts(conn, "0" * 16) is None
    conn.commit()

    pf = ws.principal_facts(conn, "bob")
    assert pf["kind"] == "user" and pf["status"] == "active" and pf["groups"] == []
    assert ws.principal_facts(conn, "nobody") is None
    conn.rollback()


def test_principal_facts_carry_group_grants_and_memberships(conn):
    gid = ws.create_group(conn, "Ops", "alice")
    ws.add_group_member(conn, gid, "bob", "alice")
    store.set_grant(conn, gid, "cat_default", "read", "alice")
    store.set_grant(conn, "bob", "ns_default", "content", "alice")
    conn.commit()
    pf = ws.principal_facts(conn, "bob")
    assert pf["groups"] == [gid]
    assert sorted(pf["grants"], key=lambda g: g["scope"]) == [
        {"scope": "cat_default", "privilege": "read", "via": gid},
        {"scope": "ns_default", "privilege": "content", "via": None}]
    assert pf["memberships"] == [{"workspace": "ws_default", "ws_role": "operator", "via": None}]
    names = {p["id"]: p for p in ws.list_principals(conn, "group", None)}
    assert names[gid]["name"] == "Ops"
    assert [p["id"] for p in ws.list_principals(conn, None, "ali")] == ["alice"]


def test_a_group_cannot_contain_a_group(conn):
    a = ws.create_group(conn, "A", "alice")
    b = ws.create_group(conn, "B", "alice")
    conn.commit()
    with pytest.raises(ws.WorkspaceWriteError) as e:
        ws.add_group_member(conn, a, b, "alice")
    assert str(e.value) == "a group cannot contain a group"
    conn.rollback()
    with pytest.raises(ws.WorkspaceWriteError):
        ws.add_group_member(conn, "alice", "bob", "alice")  # not a group
    conn.rollback()
    with pytest.raises(ws.WorkspaceWriteError):
        ws.create_group(conn, "A", "alice")  # names are unique among groups
    conn.rollback()


def test_deleting_a_group_removes_its_memberships_and_grants(conn):
    gid = ws.create_group(conn, "Ops", "alice")
    ws.add_group_member(conn, gid, "bob", "alice")
    ws.set_member(conn, "ws_default", gid, "admin", "alice")
    store.set_grant(conn, gid, "cat_default", "read", "alice")
    conn.commit()
    epoch, version = _epoch(conn), store.hierarchy_version(conn)
    assert ws.rename_group(conn, gid, "Operations", "alice") is True
    assert ws.delete_group(conn, gid, "alice") is True
    conn.commit()
    assert _epoch(conn) == epoch + 1 and store.hierarchy_version(conn) > version
    assert ws.principal_facts(conn, "bob")["groups"] == []
    assert store.grants_for(conn, gid) == []
    assert ws.delete_group(conn, gid, "alice") is False


def test_runs_schema_must_be_in_a_read_write_bound_catalog(conn):
    fin = store.create_catalog(conn, "Finance", "alice")
    pay = store.create_namespace(conn, fin, "Payroll", "alice")
    conn.commit()
    for bindings in ([], [{"catalog": fin, "access": "read_only"}], [{"catalog": "cat_default"}]):
        with pytest.raises(ws.WorkspaceWriteError) as e:
            ws.create_workspace(conn, "Finance", "", bindings, pay, [], [], False, "alice")
        assert str(e.value) == "the runs schema must be in a catalog bound read_write"
        conn.rollback()
    version = store.hierarchy_version(conn)
    wid = ws.create_workspace(conn, "Finance", "", [{"catalog": fin, "access": "read_write"}], pay, ["bob"],
                              ["alice"], True, "alice")
    conn.commit()
    assert wid.startswith("ws_") and store.hierarchy_version(conn) > version  # grants bump too (slice 2)
    assert {"scope": pay, "privilege": "read"} in store.grants_for(conn, "bob")
    assert sorted((m["principal"], m["ws_role"]) for m in ws.list_members(conn, wid)) == \
        [("alice", "admin"), ("bob", "operator")]
    summary = ws.workspace_summary(conn, wid)
    assert summary["runs_schema_id"] == pay and summary["bindings"] == [{"catalog": fin, "name": "Finance", "access": "read_write"}]
    assert summary["proxy_public_url"] == "http://127.0.0.1:8760"
    # The runs schema's catalog cannot lose its read_write binding; an update cannot point outside the bindings.
    with pytest.raises(ws.WorkspaceWriteError):
        ws.set_binding(conn, wid, fin, "read_only", "alice")
    conn.rollback()
    with pytest.raises(ws.WorkspaceWriteError):
        ws.remove_binding(conn, wid, fin, "alice")
    conn.rollback()
    with pytest.raises(ws.WorkspaceWriteError):
        ws.update_workspace(conn, wid, "alice", runs_schema_id="ns_default")
    conn.rollback()
    with pytest.raises(ws.WorkspaceWriteError):
        ws.create_workspace(conn, "Finance", "", [{"catalog": fin}], pay, [], [], False, "alice")  # duplicate name
    conn.rollback()
    with pytest.raises(ws.WorkspaceWriteError):
        ws.create_workspace(conn, "X", "", [{"catalog": "cat_missing"}], None, [], [], False, "alice")
    conn.rollback()
    with pytest.raises(ws.WorkspaceWriteError):
        ws.create_workspace(conn, "Y", "", [], None, ["nobody"], [], False, "alice")
    conn.rollback()
    rows = {w["id"]: w for w in ws.account_workspaces(conn)}
    assert rows[wid]["members"] == 2 and rows[wid]["tokens"] == 0 and rows[wid]["runs_30d"] == 0


def test_new_reserved_usernames_are_refused():
    for name in ("grp_0123456789abcdef", "sp_x", "asset_x", "ws_default", "ccwt_abc", "GRP_x"):
        assert ws.reserved_name(name) is True, name
    for name in ("alice", "admin", "group", "wsx", "sp", "x_grp_"):
        assert ws.reserved_name(name) is False, name


def test_user_mirror_disables_a_deleted_user_and_withdraws(conn):
    epoch = _epoch(conn)
    conn.commit()
    ws.mirror_users(conn, [("alice", "admin", True), ("carol", "operator", True)])  # bob deleted, carol re-enabled
    conn.commit()
    status = dict(conn.execute("SELECT principal_id, status FROM cc_principals").fetchall())
    assert status == {"alice": "active", "bob": "disabled", "carol": "active"}
    assert _epoch(conn) == epoch + 1
    ws.mirror_users(conn, [("dave", "viewer", True)], complete=False)  # one new user: others untouched
    conn.commit()
    assert dict(conn.execute("SELECT principal_id, status FROM cc_principals").fetchall())["alice"] == "active"
    assert _epoch(conn) == epoch + 1


def test_auth_event_totals_sum_the_last_days(conn):
    conn.execute("""INSERT INTO cc_auth_events (minute, outcome, workspace_id, token_id, count) VALUES
                    (date_trunc('minute', NOW()), 'invalid_credential', '', '', 3),
                    (date_trunc('minute', NOW()) - interval '1 minute', 'invalid_credential', '', '', 2),
                    (date_trunc('minute', NOW()) - interval '30 days', 'invalid_credential', '', '', 9),
                    (date_trunc('minute', NOW()), 'unattributed', 'ws_default', '', 1)""")
    assert sorted((r["outcome"], r["workspace"], r["count"]) for r in ws.auth_event_totals(conn)) == \
        [("invalid_credential", "", 5), ("unattributed", "ws_default", 1)]


def test_the_dashboard_start_runs_the_migration_and_mirrors_users(dsn):
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        c.commit()
    _DashboardDB(dsn)._pool.close()  # no user store (a CLI command): tables only, the migration waits
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT COUNT(*) FROM cc_schema_migrations").fetchone()[0] == 0
    _DashboardDB(dsn, users=USERS)._pool.close()
    _DashboardDB(dsn, users=[("alice", "admin", True)])._pool.close()  # bob and carol deleted since
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT name FROM cc_schema_migrations").fetchall() == [("c3_r2s1_seed",)]
        assert sorted(c.execute("SELECT principal_id, status FROM cc_principals").fetchall()) == \
            [("alice", "active"), ("bob", "disabled"), ("carol", "disabled")]
        assert c.execute("SELECT COUNT(*) FROM cc_workspace_members").fetchone()[0] == 3
        assert c.execute("SELECT epoch FROM cc_auth_meta").fetchone()[0] == 2  # bob's disable withdrew


def test_token_facts_time_out_after_one_second_even_on_an_autocommit_connection(conn, dsn):
    import time
    import psycopg
    tok = ws.create_token(conn, "ws_default", "bob", "t", 7, None, actor="bob")
    conn.commit()
    with psycopg.connect(dsn, autocommit=True) as pooled, psycopg.connect(dsn) as blocker:
        assert ws.token_facts(pooled, tok["token_id"])["principal"] == "bob"
        blocker.execute("LOCK TABLE cc_workspace_tokens IN ACCESS EXCLUSIVE MODE")
        t0 = time.monotonic()
        with pytest.raises(psycopg.errors.QueryCanceled):
            ws.token_facts(pooled, tok["token_id"])
        assert time.monotonic() - t0 < 5
        blocker.rollback()
        # The timeout was scoped to the lookup: the connection's own setting is back.
        assert pooled.execute("SHOW statement_timeout").fetchone()[0] == "0"
        assert ws.token_facts(pooled, tok["token_id"])["facts"]["revoked"] is False


def test_only_users_and_service_principals_hold_tokens(conn):
    gid = ws.create_group(conn, "Ops", "alice")
    conn.commit()
    with pytest.raises(ws.WorkspaceWriteError) as e:
        ws.create_token(conn, "ws_default", gid, "t", 7, None, actor="alice")
    assert str(e.value) == "only a user or service principal can hold a token"
    conn.rollback()


def test_concurrent_settings_changes_do_not_overwrite_each_other(conn, dsn):
    import threading
    import psycopg
    ws.put_settings(conn, {"allow_client_provider_keys": True}, "alice")
    conn.commit()
    with psycopg.connect(dsn) as other:
        ws.put_settings(conn, {"allow_client_provider_keys": False}, "alice")  # a tightening, not yet committed
        done = threading.Event()

        def later():
            ws.put_settings(other, {"token_max_days": 180}, "bob")
            other.commit()
            done.set()
        t = threading.Thread(target=later)
        t.start()
        assert not done.wait(0.5)  # waits for the row lock
        conn.commit()
        t.join(5)
        assert done.is_set()
    got = ws.get_settings(conn)
    assert got["allow_client_provider_keys"] is False and got["token_max_days"] == 180


def test_mirror_users_disables_any_source_but_enables_only_local(conn):
    from context_compiler import idp_store as ids
    pid = ids.upsert_idp_user(conn, "entra", "oid-mirror", "nia", "Nia", None, True)
    before = int(conn.execute("SELECT epoch FROM cc_auth_meta WHERE id = 1").fetchone()[0])
    ws.mirror_users(conn, [(pid, "viewer", False)], complete=False)  # a dashboard disable or delete
    assert conn.execute("SELECT status FROM cc_principals WHERE principal_id = %s", (pid,)).fetchone()[0] == "disabled"
    assert int(conn.execute("SELECT epoch FROM cc_auth_meta WHERE id = 1").fetchone()[0]) > before  # withdrawn
    ws.mirror_users(conn, [(pid, "viewer", True)], complete=True)  # an enable never reaches a non-local principal
    assert conn.execute("SELECT status FROM cc_principals WHERE principal_id = %s", (pid,)).fetchone()[0] == "disabled"


def _live_tokens(conn, pid):
    return conn.execute("""SELECT COUNT(*) FROM cc_workspace_tokens WHERE principal_id = %s AND revoked_at IS NULL""",
                        (pid,)).fetchone()[0]


def test_a_mirrored_disable_revokes_the_principals_tokens(conn):
    from context_compiler import idp_store as ids
    pid = ids.upsert_idp_user(conn, "entra", "oid-tok", "tia", "Tia", None, True)
    ws.mirror_users(conn, [("lou", "viewer", True)], complete=False)
    for p in (pid, "lou"):
        ws.set_member(conn, "ws_default", p, "user", "alice")
        ws.create_token(conn, "ws_default", p, "t", 30, None, actor=p)
    ws.mirror_users(conn, [(pid, "viewer", False)], complete=False)  # the single-user path (dashboard disable)
    assert _live_tokens(conn, pid) == 0
    assert conn.execute("SELECT revoke_reason FROM cc_workspace_tokens WHERE principal_id = %s",
                        (pid,)).fetchone()[0] == "disabled"
    ids.set_principal_active(conn, pid, True, "scim")  # the provider re-enables: the old token stays revoked
    assert _live_tokens(conn, pid) == 0
    assert _live_tokens(conn, "lou") == 1
    ws.mirror_users(conn, [], complete=True)  # the startup sweep: lou is no longer in the user store
    assert _live_tokens(conn, "lou") == 0
    assert conn.execute("SELECT revoke_reason FROM cc_workspace_tokens WHERE principal_id = 'lou'"
                        ).fetchone()[0] == "disabled"
