"""The R2 slice 2 store on a scratch Postgres database (never ccdb): the additive `-- R2 slice 2` DDL, the tool
registry over R1 assets, the org tool policy, content-free decision records and per-minute counts, and the writes
that withdraw access (epoch bump + NOTIFY cc_auth in the same transaction) versus those that only bump the version."""
from __future__ import annotations

import re
import time
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store, tool_access_store as tas, workspace_store as ws

pytestmark = requires_postgres

USERS = [("alice", "admin", True), ("bob", "viewer", True)]
EXISTING = ("cc_catalog_meta", "cc_organizations", "cc_catalogs", "cc_namespaces", "cc_assets", "cc_catalog_grants",
            "cc_run_namespaces", "cc_namespace_budgets", "cc_runs", "cc_principals", "cc_workspaces",
            "cc_workspace_bindings", "cc_workspace_members", "cc_org_settings", "cc_auth_meta",
            "cc_dataplane_replicas", "cc_auth_events", "cc_tool_decisions")


def _before_slice2() -> str:
    return store.CATALOG_SCHEMA_SQL.split("-- R2 slice 2", 1)[0]


def _slice2() -> str:
    return store.CATALOG_SCHEMA_SQL.split("-- R2 slice 2", 1)[1]


def _columns(c, tables=None) -> list:
    rows = c.execute("""SELECT table_name, column_name, data_type, is_nullable, column_default
                        FROM information_schema.columns WHERE table_schema = current_schema()
                        ORDER BY table_name, ordinal_position""").fetchall()
    return [r for r in rows if tables is None or r[0] in tables]


@pytest.fixture
def dsn():
    with scratch_dsn("cc_tas") as d:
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


def test_the_slice2_block_has_no_alter_and_applying_twice_changes_nothing(conn):
    assert store.CATALOG_SCHEMA_SQL.count("-- R2 slice 2") == 1
    # the block runs to the end of the schema, where later tracks append `ALTER TABLE .. ADD COLUMN IF NOT EXISTS` (additive)
    assert not re.search(r"\bALTER\b(?!\s+TABLE\s+\w+\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS)", _slice2(), re.IGNORECASE)
    assert all(re.search(r"IF NOT EXISTS|ON CONFLICT", stmt) for stmt in _slice2().split(";") if stmt.strip())
    before = _columns(conn)
    seeds = conn.execute("SELECT COUNT(*) FROM cc_tool_policy").fetchone()
    version = store.hierarchy_version(conn)
    store.ensure_schema(conn)
    conn.commit()
    assert _columns(conn) == before
    assert seeds == (1,) and conn.execute("SELECT COUNT(*) FROM cc_tool_policy").fetchone() == seeds
    assert store.hierarchy_version(conn) == version


def test_existing_tables_are_not_altered(dsn):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        c.execute(_before_slice2())
        # the access plan's workspace-role set is a later migration that ensure_schema also runs; it belongs to the old state
        c.execute("""ALTER TABLE cc_workspace_members DROP CONSTRAINT cc_workspace_members_ws_role_check;
                     ALTER TABLE cc_workspace_members ADD CONSTRAINT cc_workspace_members_ws_role_check
                         CHECK (ws_role IN ('admin', 'operator', 'viewer', 'user'));
                     ALTER TABLE cc_workspace_members ALTER COLUMN ws_role SET DEFAULT 'operator'""")
        c.commit()
        old = _columns(c, EXISTING)
        assert {r[0] for r in old} == set(EXISTING)
        assert not _columns(c, ("cc_tool_policy", "cc_tool_access_decisions", "cc_tool_access_minutes"))
        store.ensure_schema(c)
        c.commit()
        assert _columns(c, EXISTING) == old


def test_policy_is_seeded_allow(conn):
    p = tas.get_policy(conn)
    assert p["unregistered_tools"] == "allow" and p["updated_by"] == "system"
    registry, policy, version = tas.read_registry(conn)
    assert (registry, policy, version) == ([], "allow", store.hierarchy_version(conn))


def test_every_withdrawing_write_bumps_the_epoch_and_notifies(conn, dsn):
    import psycopg
    store.set_grant(conn, "bob", "ns_default", "manage", "alice")
    store.set_grant(conn, "carol", "ns_default", "read", "alice")
    conn.commit()
    made = {}
    with psycopg.connect(dsn, autocommit=True) as listener:
        listener.execute("LISTEN cc_auth")
        writes = [
            ("register", lambda: made.setdefault("t", tas.register_tool(conn, "ns_default", "tool", "Bash", "", "a"))),
            ("register server", lambda: tas.register_tool(conn, "ns_default", "mcp_server", "github", "", "a")),
            ("R1 asset endpoint, kind tool", lambda: store.add_asset(conn, "ns_default", "tool", "Edit", "", "a")),
            ("unregister", lambda: tas.unregister_tool(conn, made["t"], "a")),
            ("grant lowered", lambda: store.set_grant(conn, "bob", "ns_default", "read", "alice")),
            ("grant revoke", lambda: store.revoke_grant(conn, "carol", "ns_default")),
            ("policy to withhold", lambda: tas.put_policy(conn, "withhold", "alice")),
        ]
        for label, write in writes:
            epoch, version = _epoch(conn), store.hierarchy_version(conn)
            conn.commit()
            assert write(), label
            conn.commit()
            got = list(listener.notifies(timeout=2.0, stop_after=1))
            assert [(n.channel, n.payload) for n in got] == [("cc_auth", str(epoch + 1))], label
            assert _epoch(conn) == epoch + 1, label
            assert store.hierarchy_version(conn) == version + 1, label
            assert list(listener.notifies(timeout=0.2)) == [], label  # exactly one per write
    assert tas.read_registry(conn)[1] == "withhold"


def test_loosening_writes_bump_the_version_only(conn, dsn):
    import psycopg
    tas.put_policy(conn, "withhold", "alice")
    store.set_grant(conn, "bob", "ns_default", "browse", "alice")
    conn.commit()
    with psycopg.connect(dsn, autocommit=True) as listener:
        listener.execute("LISTEN cc_auth")
        writes = [
            ("new grant", lambda: store.set_grant(conn, "dave", "ns_default", "read", "alice")),
            ("grant raised", lambda: store.set_grant(conn, "bob", "ns_default", "read", "alice")),
            ("grant same", lambda: store.set_grant(conn, "bob", "ns_default", "read", "alice")),
            ("policy to allow", lambda: tas.put_policy(conn, "allow", "alice")),
            ("asset of another kind", lambda: store.add_asset(conn, "ns_default", "agent", "payroll bot", "", "a")),
        ]
        for label, write in writes:
            epoch, version = _epoch(conn), store.hierarchy_version(conn)
            conn.commit()
            write()
            conn.commit()
            assert _epoch(conn) == epoch, label
            assert store.hierarchy_version(conn) == version + 1, label
            assert list(listener.notifies(timeout=0.3)) == [], label
        # No change, no bump; an unknown registration or grant changes nothing.
        version, epoch = store.hierarchy_version(conn), _epoch(conn)
        assert tas.put_policy(conn, "allow", "alice") is False
        assert tas.unregister_tool(conn, "asset_0000000000000000", "alice") is False
        assert store.revoke_grant(conn, "nobody", "ns_default") is False
        conn.commit()
        assert (store.hierarchy_version(conn), _epoch(conn)) == (version, epoch)
        assert list(listener.notifies(timeout=0.3)) == []
    with pytest.raises(tas.ToolAccessWriteError):
        tas.put_policy(conn, "deny", "alice")


def test_tool_names_are_validated_per_kind(conn):
    for name in ("Bash", "mcp__github__create_issue", "web_search", "a.b:c-d_e", "x" * 128):
        tas.register_tool(conn, "ns_default", "tool", name, "", "alice")
    for name in ("github", "my-server_2", "s" * 64):
        tas.register_tool(conn, "ns_default", "mcp_server", name, "", "alice")
    conn.commit()
    bad = [("tool", ""), ("tool", "x" * 129), ("tool", "has space"), ("tool", "slash/tool"), ("tool", "Bash\n"),
           ("tool", "é"), ("mcp_server", "s" * 65), ("mcp_server", "a.b"), ("mcp_server", "a:b"),
           ("mcp_server", "My Server"), ("tool", None)]
    for kind, name in bad:
        with pytest.raises(tas.ToolAccessWriteError) as e:
            tas.register_tool(conn, "ns_default", kind, name, "", "alice")
        assert name is None or name == "" or name not in str(e.value)  # fixed messages, never the input
        conn.rollback()
        with pytest.raises(store.CatalogWriteError):  # the R1 endpoint's store call applies the same rule
            store.add_asset(conn, "ns_default", kind, name, "", "alice")
        conn.rollback()
    for kind in ("agent", "dataset"):
        with pytest.raises(tas.ToolAccessWriteError):
            tas.register_tool(conn, "ns_default", kind, "Bash2", "", "alice")
        conn.rollback()
    with pytest.raises(tas.ToolAccessWriteError):  # duplicate
        tas.register_tool(conn, "ns_default", "tool", "Bash", "", "alice")
    conn.rollback()
    with pytest.raises(tas.ToolAccessWriteError):  # unknown schema
        tas.register_tool(conn, "ns_nope", "tool", "Bash", "", "alice")
    conn.rollback()
    registry, policy, _ = tas.read_registry(conn)
    assert len(registry) == 8 and policy == "allow"
    assert [r["asset_id"] for r in registry] == sorted(r["asset_id"] for r in registry)
    assert set(registry[0]) == {"asset_id", "kind", "name", "namespace"}
    assert {r["namespace"] for r in registry} == {"ns_default"}


def test_decision_rows_have_no_free_text_column(conn):
    cols = [r[1] for r in _columns(conn, ("cc_tool_access_decisions",))]
    assert cols == ["id", "created_at", *tas.DECISION_COLUMNS]
    assert not {"arguments", "input", "description", "schema", "content", "message", "detail"} & set(cols)
    types = {r[1]: (r[2], r[3]) for r in _columns(conn, ("cc_tool_access_decisions",))}
    assert types["tool"][0] == "character varying" and types["reason"][0] == "character varying"
    assert types["chain"][0] == "jsonb"
    lengths = dict(conn.execute("""SELECT column_name, character_maximum_length FROM information_schema.columns
                                   WHERE table_name = 'cc_tool_access_decisions'
                                   AND data_type = 'character varying'""").fetchall())
    assert lengths == {"workspace_id": 48, "principal_id": 255, "phase": 8, "tool": 128, "asset_id": 48,
                       "outcome": 16, "reason": 32}
    rid, run = str(uuid.uuid4()), str(uuid.uuid4())
    rows = [{"request_id": rid, "run_id": run, "workspace_id": "ws_default", "principal_id": "bob",
             "chain": ["bob", "sp_agent"], "phase": "request", "tool": "Bash", "asset_id": "asset_1",
             "outcome": "withheld", "reason": "no_grant", "chain_failed": 1, "policy_version": 7,
             "arguments": {"cmd": "rm -rf /"}, "description": "SECRET-DESC"},
            {"request_id": rid, "workspace_id": "ws_default", "chain": [], "phase": "reply", "tool": "Edit",
             "outcome": "refused", "reason": "unregistered", "policy_version": 7},
            {"request_id": "not-a-uuid", "workspace_id": "ws_default", "phase": "reply", "tool": "X",
             "outcome": "withheld", "reason": "r", "policy_version": 1},
            {"request_id": rid, "workspace_id": "ws_default", "phase": "reply", "tool": "X",
             "outcome": "allowed", "reason": "r", "policy_version": 1}]
    assert tas.insert_decisions(conn, rows) == 2
    conn.commit()
    dumped = repr(conn.execute("SELECT * FROM cc_tool_access_decisions").fetchall())
    assert "rm -rf" not in dumped and "SECRET-DESC" not in dumped
    got = tas.workspace_access(conn, "ws_default")
    assert [(r["tool"], r["outcome"], r["chain"], r["chain_failed"], r["run_id"]) for r in got["rows"]] == \
        [("Edit", "refused", [], None, None), ("Bash", "withheld", ["bob", "sp_agent"], 1, run)]
    assert [r["tool"] for r in tas.workspace_access(conn, "ws_default", principal_id="bob")["rows"]] == ["Bash"]
    assert tas.workspace_access(conn, "ws_other")["rows"] == []


def test_minutes_upsert_adds(conn):
    now = int(time.time())
    minute = now // 60 * 60
    assert tas.upsert_minutes(conn, {(now, "ws_default", "Bash", "withheld"): 2,
                                     (now, "ws_default", "Read", "allowed"): 5,
                                     (now, "ws_default", "Glob", "unregistered"): 3,
                                     (now, "ws_x", "Glob", "unregistered"): 1,
                                     (now, "ws_default", "Bad", "nope"): 1,
                                     (now, "ws_default", "Zero", "allowed"): 0}) == 4
    conn.commit()
    assert tas.upsert_minutes(conn, {(minute + 5, "ws_default", "Bash", "withheld"): 3}) == 1
    conn.commit()
    rows = conn.execute("SELECT extract(epoch FROM minute)::bigint, workspace_id, tool, outcome, count "
                        "FROM cc_tool_access_minutes ORDER BY tool, workspace_id").fetchall()
    assert rows == [(minute, "ws_default", "Bash", "withheld", 5), (minute, "ws_default", "Glob", "unregistered", 3),
                    (minute, "ws_x", "Glob", "unregistered", 1), (minute, "ws_default", "Read", "allowed", 5)]
    counts = {(c["tool"], c["outcome"]): c["count"] for c in tas.workspace_access(conn, "ws_default")["counts"]}
    assert counts == {("Bash", "withheld"): 5, ("Glob", "unregistered"): 3, ("Read", "allowed"): 5}
    assert {(a["workspace"], a["tool"], a["count"]) for a in tas.account_access(conn)} == \
        {("ws_default", "Bash", 5), ("ws_default", "Glob", 3), ("ws_x", "Glob", 1), ("ws_default", "Read", 5)}
    top = tas.top_unregistered(conn)
    assert [(t["tool"], t["count"], t["workspaces"]) for t in top] == [("Glob", 4, 2)]


def test_registrations_name_catalog_schema_and_reachable_workspaces(conn):
    cid = store.create_catalog(conn, "Tools", "alice")
    nid = store.create_namespace(conn, cid, "Dev", "alice")
    wid = ws.create_workspace(conn, "Payments", "", [{"catalog": cid, "access": "read_only"}], None, ["bob"], [],
                              False, "alice")
    a = tas.register_tool(conn, nid, "mcp_server", "github", "GitHub MCP", "alice")
    b = tas.register_tool(conn, "ns_default", "tool", "Bash", "", "alice")
    store.add_asset(conn, nid, "agent", "bot", "", "alice")  # not a registration
    conn.commit()
    regs = {r["asset_id"]: r for r in tas.registrations(conn)}
    assert set(regs) == {a, b}
    assert regs[a]["catalog_id"] == cid and regs[a]["namespace_id"] == nid and regs[a]["namespace"] == "Dev"
    assert regs[a]["catalog"] == "Tools" and regs[a]["kind"] == "mcp_server"
    assert regs[a]["workspaces"] == [{"id": wid, "name": "Payments"}]
    assert regs[b]["workspaces"] == [{"id": "ws_default", "name": "Default"}]


def test_r1_asset_endpoint_kinds_still_accepted(conn):
    version = store.hierarchy_version(conn)
    for kind in ("agent", "skill", "dataset", "policy", "prompt"):
        store.add_asset(conn, "ns_default", kind, f"my {kind}", "", "alice")  # R1 names (spaces) still accepted
    store.add_asset(conn, "ns_default", "mcp_server", "github", "", "alice")
    store.add_asset(conn, "ns_default", "tool", "Bash", "", "alice")
    conn.commit()
    assert set(store.ASSET_KINDS) >= {"agent", "skill", "mcp_server", "dataset", "policy", "prompt", "tool"}
    assert store.hierarchy_version(conn) == version + 7
    kinds = {a["kind"] for a in store.assets_in(conn, "ns_default")}
    assert kinds == {"agent", "skill", "mcp_server", "dataset", "policy", "prompt", "tool"}
    assert [r["name"] for r in tas.read_registry(conn)[0]] in (["github", "Bash"], ["Bash", "github"])


def test_an_r1_server_name_breaking_the_4_1_rule_is_read_and_left_to_cc_catalog(conn):
    """R1 accepted any NAME_RE name for an mcp_server asset (e.g. `My Server`); read_registry returns the row as is,
    and cc-catalog's Registry::build skips it (governs nothing) instead of refusing the snapshot (plan decision T6;
    conformance case 31)."""
    conn.execute("""INSERT INTO cc_assets (asset_id, namespace_id, kind, name, description, created_by)
                    VALUES ('asset_0000000000000001', 'ns_default', 'mcp_server', 'My Server', '', 'r1')""")
    tas.register_tool(conn, "ns_default", "mcp_server", "github", "", "alice")
    conn.commit()
    names = sorted(r["name"] for r in tas.read_registry(conn)[0])
    assert names == ["My Server", "github"]


def test_both_tables_are_in_the_retention_list():
    from context_compiler.metrics.postgres import RETENTION_TABLES
    assert ("cc_tool_access_decisions", "created_at") in RETENTION_TABLES
    assert ("cc_tool_access_minutes", "minute") in RETENTION_TABLES


def test_unregistering_a_tool_removes_the_grants_on_its_asset(conn):
    """Contract 5: a grant on an asset is a grant on that registration; unregistering it leaves no orphan grant row
    (one the revoke route could no longer reach: it answers 404 for an unknown asset)."""
    aid = tas.register_tool(conn, "ns_default", "tool", "refund_payment", "", "alice")
    other = tas.register_tool(conn, "ns_default", "tool", "lookup", "", "alice")
    store.set_grant(conn, "bob", aid, "read", "alice")
    store.set_grant(conn, "bob", other, "read", "alice")
    store.set_grant(conn, "bob", "ns_default", "browse", "alice")
    conn.commit()
    assert tas.unregister_tool(conn, aid, "alice") is True
    conn.commit()
    left = conn.execute("SELECT scope_id FROM cc_catalog_grants WHERE principal = 'bob' ORDER BY scope_id").fetchall()
    assert sorted(r[0] for r in left) == sorted([other, "ns_default"])


def test_an_mcp_server_registration_never_duplicates_or_shadows_a_gateway_server(conn):
    """C3 R3: once `github` has an MCP gateway row, no namespace (any catalog) may register an `mcp_server` whose
    keys could be github's: the same name (any case) or one that shadows it (`github_`, `github__x`, `git` is fine).
    Without a gateway row, same-named registrations in other namespaces stay allowed (R2 slice 2 behaviour)."""
    from context_compiler import mcp_store
    gh = tas.register_tool(conn, "ns_default", "mcp_server", "github", "", "alice")
    other_cat = store.create_catalog(conn, "Other", "alice")
    other = store.create_namespace(conn, other_cat, "Elsewhere", "alice")
    conn.commit()
    tas.register_tool(conn, other, "mcp_server", "github", "", "alice")  # no gateway row yet: allowed
    conn.rollback()
    mcp_store.create_server(conn, gh, "https://mcp.example.com/mcp", actor="alice")
    conn.commit()
    for name in ("github", "GitHub", "github_", "github__x", "GITHUB__issues"):
        with pytest.raises(tas.ToolAccessWriteError) as e:
            tas.register_tool(conn, other, "mcp_server", name, "", "alice")
        assert name not in str(e.value)
        conn.rollback()
        with pytest.raises(store.CatalogWriteError):  # the R1 asset endpoint's store call too
            store.add_asset(conn, other, "mcp_server", name, "", "alice")
        conn.rollback()
    for name in ("git", "gitlab", "hub"):
        tas.register_tool(conn, other, "mcp_server", name, "", "alice")
    tas.register_tool(conn, other, "tool", "github", "", "alice")  # a tool key is not a server's
    conn.commit()
