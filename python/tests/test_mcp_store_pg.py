"""C3 R3 MCP gateway tables and store (mcp_store.py) on a scratch Postgres database."""
import hashlib
import json
import re

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog, catalog_store as store, mcp_store as ms, rls, tool_access_store as tas

pytestmark = requires_postgres
USERS = [("alice", "admin", True)]
EP = "https://mcp.example.com/mcp"
MARK = "ZZMARKZZ"


@pytest.fixture
def dsn():
    with scratch_dsn("cc_mcp") as d:
        yield d


@pytest.fixture
def conn(dsn, monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    for k in ("CC_MCP_ALLOWED_HOSTS", "CC_MCP_ALLOW_LOOPBACK_HTTP", "CC_MCP_SECRETS_DIR"):
        monkeypatch.delenv(k, raising=False)
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        c.test_dsn = dsn
        yield c


def _epoch(c):
    return int(c.execute("SELECT epoch FROM cc_auth_meta WHERE id = 1").fetchone()[0])


def _asset(c, name="github", kind="mcp_server", ns="ns_default"):
    aid = store.add_asset(c, ns, kind, name, "", "alice")
    c.commit()
    return aid


def _server(c, name="github", **kw):
    sid = ms.create_server(c, _asset(c, name), kw.pop("endpoint", EP), actor="alice", **kw)
    c.commit()
    return sid


def _snap(instructions="hi", tools=("a", "b"), desc=""):
    out = catalog.mcp_snapshot(instructions, [{"name": t, "description": desc} for t in tools], [])
    assert out["ok"], out
    return out["digest"], out["snapshot"]


def _status(c, sid):
    return ms.get_server(c, sid)["status"]


def _block() -> str:
    return store.CATALOG_SCHEMA_SQL.split("-- C3 R3 mcp gateway", 1)[1].split("\n", 1)[1]


# --- schema --------------------------------------------------------------------------------------------------------

def test_the_block_is_additive_and_applying_twice_changes_nothing(conn):
    assert store.CATALOG_SCHEMA_SQL.count("-- C3 R3 mcp gateway") == 1
    block = _block()
    # the block runs to the end of the schema, where later tracks append `ALTER TABLE .. ADD COLUMN IF NOT EXISTS` (additive)
    assert not re.search(r"\b(DROP|UPDATE|DELETE)\b", block, re.IGNORECASE)
    assert not re.search(r"\bALTER\b(?!\s+TABLE\s+\w+\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS)", block, re.IGNORECASE)
    for stmt in [s.strip() for s in block.split(";") if s.strip() and not s.strip().startswith("--")]:
        assert (stmt.upper().startswith(("CREATE TABLE IF NOT EXISTS", "CREATE INDEX IF NOT EXISTS"))
                or re.match(r"ALTER TABLE \w+ ADD COLUMN IF NOT EXISTS ", stmt, re.IGNORECASE)), stmt
    count = "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = current_schema()"
    before = conn.execute(count).fetchone()
    store.ensure_schema(conn)
    store.ensure_schema(conn)
    conn.commit()
    assert conn.execute(count).fetchone() == before


def test_the_phase_check_is_migrated_idempotently(conn):
    assert set(tas.PHASES) == {"request", "reply", "mcp_list", "mcp_call", "a2a_card", "a2a_call", "execute"}
    assert "SET LOCAL lock_timeout = '5s'" in store.PHASE_MIGRATION_SQL
    rid = "11111111-1111-1111-1111-111111111111"
    rows = [{"request_id": rid, "workspace_id": "ws_default", "phase": p, "tool": "mcp__github__x",
             "outcome": "withheld" if p == "mcp_list" else "refused", "reason": "server_quarantined"}
            for p in ("mcp_list", "mcp_call")]
    assert tas.insert_decisions(conn, rows) == 2
    conn.commit()
    import psycopg
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("""INSERT INTO cc_tool_access_decisions (request_id, workspace_id, phase, tool, outcome, reason,
                        policy_version) VALUES (%s, 'ws_default', 'mcp_xyz', 't', 'refused', 'r', 1)""", (rid,))
    conn.rollback()
    # an install from before the gateway: the old CHECK is replaced, once
    conn.execute("ALTER TABLE cc_tool_access_decisions DROP CONSTRAINT cc_tool_access_decisions_phase_check")
    conn.execute("DELETE FROM cc_tool_access_decisions")
    conn.execute("""ALTER TABLE cc_tool_access_decisions ADD CONSTRAINT cc_tool_access_decisions_phase_check
                    CHECK (phase IN ('request', 'reply'))""")
    conn.commit()
    store.ensure_schema(conn)
    store.ensure_schema(conn)
    conn.commit()
    assert tas.insert_decisions(conn, rows) == 2
    n = conn.execute("""SELECT COUNT(*) FROM pg_constraint WHERE conrelid = 'cc_tool_access_decisions'::regclass
                        AND contype = 'c' AND pg_get_constraintdef(oid) LIKE '%%phase%%'""").fetchone()[0]
    assert n == 1


# --- servers: validation -------------------------------------------------------------------------------------------

def _refused(fn, *a, **kw):
    with pytest.raises(ms.McpStoreError) as e:
        fn(*a, **kw)
    msg = str(e.value)
    assert MARK not in msg and "example" not in msg.lower()
    return msg


@pytest.mark.parametrize("endpoint", [
    f"http://{MARK}.example.com/mcp", f"https://user:pw@{MARK}.example.com/mcp", f"https://{MARK}.example.com/mcp#f",
    f"https://{MARK}.example.com/mcp?token=x", "ftp://example.com", "", None, 7, "https://" + "a" * 600 + ".com",
    f"https://{MARK}.example.com/\x00", "http://127.0.0.1:9/mcp", "https://169.254.169.254/latest",
    "https://localhost/mcp", "https:///nohost"])
def test_endpoint_rule_refuses_with_a_fixed_message(conn, endpoint):
    aid = _asset(conn)
    _refused(ms.create_server, conn, aid, endpoint, actor="alice")
    conn.rollback()


def test_endpoint_allowed_hosts_and_loopback_switch(conn, monkeypatch):
    aid = _asset(conn)
    monkeypatch.setenv("CC_MCP_ALLOWED_HOSTS", ".corp.net")
    _refused(ms.create_server, conn, aid, EP, actor="alice")
    conn.rollback()
    assert ms.create_server(conn, aid, "https://mcp.corp.net/mcp", actor="alice").startswith("mcp_")
    conn.rollback()
    monkeypatch.delenv("CC_MCP_ALLOWED_HOSTS")
    _refused(ms.create_server, conn, aid, "http://127.0.0.1:9/mcp", actor="alice")
    conn.rollback()
    monkeypatch.setenv("CC_MCP_ALLOW_LOOPBACK_HTTP", "1")
    sid = ms.create_server(conn, aid, "http://127.0.0.1:9/mcp", actor="alice")
    assert re.fullmatch(r"mcp_[0-9a-f]{16}", sid)
    conn.rollback()
    _refused(ms.create_server, conn, aid, f"http://{MARK}.example.com/mcp", actor="alice")  # http only for loopback
    conn.rollback()


@pytest.mark.parametrize("endpoint", [
    "https://[::ffff:127.0.0.1]/mcp", "https://[::ffff:169.254.169.254]/x", "https://[::ffff:7f00:1]/mcp",
    "https://2130706433/mcp", "https://127.1/mcp", "https://0x7f.1/mcp", "https://0177.0.0.1/mcp",
    "https://0x7f000001/mcp", "https://127.0.0.01/mcp", "https://1.2.3/mcp", "https://a.b.0x10/mcp", "https://[::1]/mcp",
    "http://[::ffff:127.0.0.1]/mcp"])
def test_endpoint_host_is_normalised_before_the_loopback_and_link_local_checks(conn, monkeypatch, endpoint):
    aid = _asset(conn)
    _refused(ms.create_server, conn, aid, endpoint, actor="alice")
    conn.rollback()


def test_numeric_ipv4_forms_are_invalid_even_with_loopback_allowed(conn, monkeypatch):
    monkeypatch.setenv("CC_MCP_ALLOW_LOOPBACK_HTTP", "1")
    aid = _asset(conn)
    for ep in ("http://2130706433/mcp", "http://127.1/mcp", "http://0x7f.0.0.1/mcp", "http://0177.0.0.1/mcp"):
        msg = _refused(ms.create_server, conn, aid, ep, actor="alice")
        assert "https://" in msg  # the invalid-endpoint message, not the loopback one
        conn.rollback()
    for ep in ("http://127.0.0.1:9/mcp", "http://[::ffff:127.0.0.1]:9/mcp", "https://8.8.8.8/mcp"):
        assert ms.create_server(conn, aid, ep, actor="alice")
        conn.rollback()
    _refused(ms.create_server, conn, aid, "https://[::ffff:169.254.169.254]/x", actor="alice")
    conn.rollback()
    assert ms.create_server(conn, aid, "https://cafe.de/mcp", actor="alice")  # hex-looking names are names
    conn.rollback()


@pytest.mark.parametrize("endpoint", [
    "https://10.0.0.5/mcp", "https://192.168.1.10/mcp", "https://172.16.0.1/mcp", "https://100.64.0.1/mcp",
    "https://[fd00::1]/mcp", "https://[fc00::5]/mcp", "https://[fe80::1]/mcp", "https://0.0.0.0/mcp",
    "https://224.0.0.1/mcp", "https://[64:ff9b::808:808]/mcp", "https://[2002:808:808::1]/mcp",
    "https://[2001::1]/mcp", "https://[::808:808]/mcp", "https://240.0.0.1/mcp", "https://198.18.0.1/mcp",
    "https://[::ffff:10.0.0.5]/mcp"])
def test_registration_refuses_non_public_address_literals(conn, monkeypatch, endpoint):
    """The connect-time address rule (mcp_gateway.address_allowed) at registration: private, shared (100.64/10),
    ULA, link-local, unspecified, multicast, reserved and the IPv6 forms that embed an IPv4 address are refused for
    an address literal, even with loopback allowed; on create and on edit."""
    monkeypatch.setenv("CC_MCP_ALLOW_LOOPBACK_HTTP", "1")
    aid = _asset(conn)
    _refused(ms.create_server, conn, aid, endpoint, actor="alice")
    conn.rollback()
    sid = ms.create_server(conn, aid, "https://8.8.8.8/mcp", actor="alice")
    _refused(ms.update_server, conn, sid, {"endpoint": endpoint})
    conn.rollback()


@pytest.mark.parametrize("ref", [f"env:{MARK}", f"env:CC_DBX_{MARK}", f"file:/etc/{MARK}", "plain-secret-" + MARK,
                                 7, "env:CC_MCP_lower" + MARK])
def test_credential_ref_rule(conn, ref):
    aid = _asset(conn)
    _refused(ms.create_server, conn, aid, EP, credential_ref=ref, actor="alice")
    conn.rollback()


@pytest.mark.parametrize("name", ["CC_MCP_SECRETS_DIR", "CC_MCP_ALLOWED_HOSTS", "CC_MCP_ALLOW_LOOPBACK_HTTP",
                                  "CC_MCP_ALLOWED_ORIGINS", "CC_MCP_GH", "CC_MCP_SECRET_"])
def test_credential_ref_never_names_a_gateway_config_variable(conn, monkeypatch, name):
    monkeypatch.setenv(name, "value")
    aid = _asset(conn)
    _refused(ms.create_server, conn, aid, EP, credential_ref="env:" + name, actor="alice")
    conn.rollback()
    assert ms.resolve_secret("env:" + name) is None
    monkeypatch.delenv(name)
    assert ms.create_server(conn, aid, EP, credential_ref="env:CC_MCP_SECRET_GH", actor="alice")
    conn.rollback()


def test_credential_ref_file_inside_the_secrets_dir(conn, monkeypatch, tmp_path):
    aid = _asset(conn)
    monkeypatch.setenv("CC_MCP_SECRETS_DIR", str(tmp_path))
    sid = ms.create_server(conn, aid, EP, credential_ref="file:gh.token", actor="alice")
    assert ms.get_server(conn, sid)["credential_ref"] == "file:gh.token"
    conn.rollback()
    _refused(ms.create_server, conn, aid, EP, credential_ref="file:../" + MARK, actor="alice")
    conn.rollback()


@pytest.mark.parametrize("header", ["Host", "cookie", "Content-Type", "Mcp-Session-Id", "MCP-Protocol-Version",
                                   "Connection", "Transfer-Encoding", "Proxy-Authorization", "Accept",
                                   "Last-Event-ID", "X " + MARK, "x" * 65, "", 5])
def test_credential_header_rule(conn, header):
    aid = _asset(conn)
    _refused(ms.create_server, conn, aid, EP, credential_ref="env:CC_MCP_SECRET_GH", credential_header=header,
             actor="alice")
    conn.rollback()


def test_credential_header_needs_a_ref(conn):
    aid = _asset(conn)
    _refused(ms.create_server, conn, aid, EP, credential_header="X-Api-Key", actor="alice")
    conn.rollback()
    sid = ms.create_server(conn, aid, EP, credential_ref="env:CC_MCP_SECRET_GH", credential_header="X-Api-Key",
                           actor="alice")
    assert ms.get_server(conn, sid)["credential_header"] == "X-Api-Key"


@pytest.mark.parametrize("ttl", [14, 3601, True, "60", 60.5])
def test_probe_ttl_bounds(conn, ttl):
    aid = _asset(conn)
    _refused(ms.create_server, conn, aid, EP, probe_ttl_s=ttl, actor="alice")
    conn.rollback()


def test_asset_must_be_a_hand_registered_mcp_server(conn):
    tool = _asset(conn, "Bash", kind="tool")
    _refused(ms.create_server, conn, tool, EP, actor="alice")
    conn.rollback()
    _refused(ms.create_server, conn, "asset_" + "0" * 16, EP, actor="alice")
    conn.rollback()
    _refused(ms.create_server, conn, MARK, EP, actor="alice")
    conn.rollback()
    aid = _asset(conn)
    conn.execute("""INSERT INTO cc_connectors (connector_id, name, host, client_id, client_secret_ref, catalog_id,
                    created_by) VALUES ('dbx_1', 'c', 'https://h', 'i', 'env:CC_DBX_X', 'cat_default', 'a')""")
    conn.execute("INSERT INTO cc_connector_nodes (connector_id, node_id, source_full_name, source_type) "
                 "VALUES ('dbx_1', %s, 'a.b.c', 'function')", (aid,))
    _refused(ms.create_server, conn, aid, EP, actor="alice")
    conn.rollback()


def test_one_gateway_row_per_server_and_names_that_shadow_are_refused(conn):
    sid = _server(conn, "github")
    assert _status(conn, sid) == "pending"
    other_ns = store.create_namespace(conn, "cat_default", "other", "alice")
    conn.commit()
    # a gateway server's name: no other mcp_server asset may take it (or shadow it), so no second row can either
    _refused(store.add_asset, conn, other_ns, "mcp_server", "github", "", "alice")  # same name
    conn.rollback()
    _refused(store.add_asset, conn, "ns_default", "mcp_server", "GitHub", "", "alice")  # differs by case only
    conn.rollback()
    _refused(store.add_asset, conn, other_ns, "mcp_server", "github_", "", "alice")  # mcp__github___t is ambiguous
    conn.rollback()
    # a same-named asset from before the gateway row (inserted directly): the gateway row is still refused
    conn.execute("""INSERT INTO cc_assets (asset_id, namespace_id, kind, name, description, created_by)
                    VALUES ('asset_00000000000000aa', %s, 'mcp_server', 'GitHub', '', 'r1')""", (other_ns,))
    conn.commit()
    _refused(ms.create_server, conn, "asset_00000000000000aa", EP, actor="alice")
    conn.rollback()
    _refused(ms.create_server, conn, _asset(conn, "a__b"), EP, actor="alice")  # '__' in the name
    conn.rollback()
    # an mcp_server registration without a gateway row still shadows
    _asset(conn, "jira_")
    _refused(ms.create_server, conn, _asset(conn, "jira"), EP, actor="alice")
    conn.rollback()
    assert ms.create_server(conn, _asset(conn, "gitlab"), EP, actor="alice")
    _refused(ms.create_server, conn, ms.get_server(conn, sid)["asset_id"], EP, actor="alice")  # asset already used
    conn.rollback()


# --- servers: writes, versions, withdrawal -------------------------------------------------------------------------

def test_writes_bump_the_version_and_withdrawals_bump_the_epoch(conn):
    aid = _asset(conn)
    v, e = store.hierarchy_version(conn), _epoch(conn)
    sid = ms.create_server(conn, aid, EP, actor="alice")
    conn.commit()
    assert store.hierarchy_version(conn) == v + 1 and _epoch(conn) == e
    assert ms.update_server(conn, sid, {"probe_ttl_s": 120}) is True
    conn.commit()
    assert store.hierarchy_version(conn) == v + 2 and _epoch(conn) == e
    assert ms.get_server(conn, sid)["probe_ttl_s"] == 120
    _refused(ms.update_server, conn, sid, {"status": "approved"})
    conn.rollback()
    _refused(ms.update_server, conn, sid, {MARK: 1})
    conn.rollback()
    assert ms.update_server(conn, "mcp_" + "0" * 16, {"probe_ttl_s": 60}) is False
    assert ms.delete_server(conn, sid) is True
    conn.commit()
    assert _epoch(conn) == e + 1 and store.hierarchy_version(conn) == v + 3
    assert ms.get_server(conn, sid) is None and ms.delete_server(conn, sid) is False


def test_an_endpoint_or_credential_change_resets_to_pending_and_withdraws(conn):
    sid = _server(conn)
    d, s = _snap()
    ms.observe(conn, sid, d, s, "r1", endpoint=EP)
    ms.approve(conn, sid, d, "alice")
    sess = ms.open_session(conn, sid, "ws_default", "alice", "tok1", "up-1")
    conn.commit()
    e = _epoch(conn)
    assert ms.update_server(conn, sid, {"endpoint": "https://mcp2.example.com/mcp"})
    conn.commit()
    row = ms.get_server(conn, sid)
    assert row["status"] == "pending" and row["approved_digest"] is None and _epoch(conn) == e + 1
    assert ms.diff(conn, sid) is None  # the old upstream's observations are gone
    assert ms.find_session(conn, sess, sid, "ws_default", "alice", "tok1") is None
    ms.observe(conn, sid, d, s, "r1", endpoint="https://mcp2.example.com/mcp")
    ms.approve(conn, sid, d, "alice")
    conn.commit()
    assert ms.update_server(conn, sid, {"credential_ref": "env:CC_MCP_SECRET_NEW"})
    conn.commit()
    assert _status(conn, sid) == "pending" and _epoch(conn) == e + 3  # approve withdrew too (old digest)


def test_unregistering_the_asset_removes_the_gateway_row(conn):
    sid = _server(conn)
    d, s = _snap()
    ms.observe(conn, sid, d, s, "r1", endpoint=EP)
    ms.open_session(conn, sid, "ws_default", "alice", "tok1", None)
    conn.commit()
    assert tas.unregister_tool(conn, ms.get_server(conn, sid)["asset_id"], "alice")
    conn.commit()
    for t in ("cc_mcp_servers", "cc_mcp_snapshots", "cc_mcp_sessions"):
        assert conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0


# --- observe / approve ---------------------------------------------------------------------------------------------

def test_observe_approve_state_machine(conn):
    sid = _server(conn)
    d1, s1 = _snap()
    d2, s2 = _snap(tools=("a", "b", "c"))
    v, e = store.hierarchy_version(conn), _epoch(conn)
    assert ms.observe(conn, sid, d1, s1, "r1", endpoint=EP) == {"status": "pending", "quarantined": False}
    conn.commit()
    assert _status(conn, sid) == "pending" and store.hierarchy_version(conn) == v and _epoch(conn) == e
    assert ms.observe(conn, sid, d2, s2, "r2", endpoint=EP)["status"] == "pending"
    conn.commit()
    assert ms.diff(conn, sid)["observed_digest"] == d2  # the newest observation
    with pytest.raises(ms.SnapshotChanged):
        ms.approve(conn, sid, d1, "alice")
    conn.rollback()
    assert ms.approve(conn, sid, d2, "alice") is True
    conn.commit()
    row = ms.get_server(conn, sid)
    assert row["status"] == "approved" and row["approved_digest"] == d2 and row["approved_by"] == "alice"
    assert store.hierarchy_version(conn) == v + 1
    # the same digest again: nothing changes
    v, e = store.hierarchy_version(conn), _epoch(conn)
    assert ms.observe(conn, sid, d2, s2, "r1", endpoint=EP) == {"status": "approved", "quarantined": False}
    conn.commit()
    assert store.hierarchy_version(conn) == v and _epoch(conn) == e
    # a rug pull: quarantined, withdrawn, notified
    import psycopg
    with psycopg.connect(conn.test_dsn, autocommit=True) as listener:
        listener.execute("LISTEN cc_auth")
        assert ms.observe(conn, sid, d1, s1, "r2", endpoint=EP) == {"status": "quarantined", "quarantined": True}
        conn.commit()
        notes = list(listener.notifies(timeout=2, stop_after=1))
    assert notes and notes[0].channel == "cc_auth" and notes[0].payload == str(e + 1)
    assert _status(conn, sid) == "quarantined" and _epoch(conn) == e + 1 and store.hierarchy_version(conn) == v + 1
    assert ms.get_server(conn, sid)["approved_digest"] == d2  # still the approved one, for the diff
    # it stays quarantined, even when the upstream reverts, until approved again
    assert ms.observe(conn, sid, d2, s2, "r1", endpoint=EP) == {"status": "quarantined", "quarantined": False}
    conn.commit()
    assert _epoch(conn) == e + 1
    dd = ms.diff(conn, sid)
    assert dd["approved_digest"] == d2 and dd["observed_digest"] == d2
    ms.observe(conn, sid, d1, s1, "r1", endpoint=EP)
    conn.commit()
    dd = ms.diff(conn, sid)
    assert dd["observed_digest"] == d1 and dd["diff"]["tools"]["removed"] == ["c"]
    assert dd["snapshot"] == s1
    assert ms.approve(conn, sid, d1, "bob") is True
    conn.commit()
    assert _status(conn, sid) == "approved" and _epoch(conn) == e + 2


def test_an_observation_of_a_replaced_endpoint_is_refused_without_a_write(conn):
    sid = _server(conn)
    d, s = _snap()
    probed = ms.get_server(conn, sid)["endpoint"]  # the probe starts against EP ...
    assert ms.update_server(conn, sid, {"endpoint": "https://mcp2.example.com/mcp"})  # ... the admin re-points it
    conn.commit()
    v, e = store.hierarchy_version(conn), _epoch(conn)
    with pytest.raises(ms.EndpointChanged) as ex:
        ms.observe(conn, sid, d, s, "r1", endpoint=probed)
    assert str(ex.value) == "endpoint_changed"
    conn.rollback()
    assert conn.execute("SELECT COUNT(*) FROM cc_mcp_snapshots").fetchone()[0] == 0
    assert store.hierarchy_version(conn) == v and _epoch(conn) == e
    with pytest.raises(ms.EndpointChanged):
        ms.observe(conn, sid, d, s, "r1", endpoint=None)
    conn.rollback()
    assert ms.observe(conn, sid, d, s, "r1", endpoint="https://mcp2.example.com/mcp")["status"] == "pending"


def test_observe_refuses_a_snapshot_that_does_not_match_its_digest(conn):
    sid = _server(conn)
    d, s = _snap()
    _refused(ms.observe, conn, sid, "0" * 64, s, "r1", endpoint=EP)
    conn.rollback()
    _refused(ms.observe, conn, sid, d, {"instructions": MARK}, "r1", endpoint=EP)
    conn.rollback()
    _refused(ms.observe, conn, sid, d, s, "r" * 49, endpoint=EP)
    conn.rollback()
    assert ms.observe(conn, "mcp_" + "0" * 16, d, s, "r1", endpoint=EP) is None
    with pytest.raises(ms.SnapshotChanged):
        ms.approve(conn, sid, d, "alice")  # nothing observed yet
    conn.rollback()
    assert ms.approve(conn, "mcp_" + "0" * 16, d, "alice") is False
    assert ms.diff(conn, sid) is None


def test_snapshot_retention_keeps_the_approved_one_and_the_last_20(conn):
    sid = _server(conn)
    d0, s0 = _snap(tools=("t0",))
    ms.observe(conn, sid, d0, s0, "r1", endpoint=EP)
    ms.approve(conn, sid, d0, "alice")
    conn.commit()
    for i in range(1, 26):
        d, s = _snap(tools=(f"t{i}",))
        ms.observe(conn, sid, d, s, "r1", endpoint=EP)
        conn.commit()
    digests = {r[0] for r in conn.execute("SELECT digest FROM cc_mcp_snapshots WHERE server_id = %s", (sid,))}
    assert len(digests) == 21 and d0 in digests


def test_read_servers_has_no_snapshot_bodies_but_the_approved_instructions(conn):
    sid = _server(conn, credential_ref="env:CC_MCP_SECRET_GH")
    d, s = _snap(instructions="be nice", tools=("x",), desc="SECRET_DESC")
    ms.observe(conn, sid, d, s, "r1", endpoint=EP)
    conn.commit()
    (row,) = ms.read_servers(conn)
    assert row["approved_instructions"] is None and row["status"] == "pending"
    ms.approve(conn, sid, d, "alice")
    conn.commit()
    (row,) = ms.read_servers(conn)
    assert row["name"] == "github" and row["server_id"] == sid and row["approved_digest"] == d
    assert row["approved_instructions"] == "be nice" and row["credential_ref"] == "env:CC_MCP_SECRET_GH"
    assert "SECRET_DESC" not in json.dumps(row)


def test_the_policy_snapshot_reads_the_servers_in_the_same_transaction(conn):
    from psycopg_pool import ConnectionPool
    from context_compiler import tool_access
    sid = _server(conn)
    pool = ConnectionPool(conn.test_dsn, min_size=1, max_size=2, open=True)
    try:
        policy = tool_access.PolicyCache(pool, None).get()
        assert [m["server_id"] for m in policy.mcp] == [sid]
        local = tool_access.PolicyCache(pool, None, mode="local").get()
        assert local.mcp == ()
    finally:
        pool.close()


# --- sessions ------------------------------------------------------------------------------------------------------

def test_sessions_bind_principal_credential_workspace_and_server(conn):
    sid = _server(conn)
    sid2 = _server(conn, "jira")
    conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_b', 'org_default', 'b')")
    sess = ms.open_session(conn, sid, "ws_default", "alice", "tok1", "upstream-xyz")
    conn.commit()
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", sess)
    row = conn.execute("SELECT * FROM cc_mcp_sessions").fetchone()
    assert sess not in json.dumps([str(v) for v in row])
    assert row[0] == hashlib.sha256(sess.encode()).hexdigest()
    found = ms.find_session(conn, sess, sid, "ws_default", "alice", "tok1")
    assert found == {"upstream_session": "upstream-xyz"}
    for args in ((sid2, "ws_default", "alice", "tok1"), (sid, "ws_b", "alice", "tok1"),
                 (sid, "ws_default", "bob", "tok1"), (sid, "ws_default", "alice", "tok2")):
        assert ms.find_session(conn, sess, *args) is None
        assert ms.touch_session(conn, sess, *args) is False
        assert ms.close_session(conn, sess, *args) is None
    assert ms.find_session(conn, "not-a-session", sid, "ws_default", "alice", "tok1") is None
    assert ms.find_session(conn, None, sid, "ws_default", "alice", "tok1") is None
    assert ms.touch_session(conn, sess, sid, "ws_default", "alice", "tok1") is True
    assert ms.close_session(conn, sess, sid, "ws_default", "alice", "tok1") == {"upstream_session": "upstream-xyz"}
    assert ms.find_session(conn, sess, sid, "ws_default", "alice", "tok1") is None


def test_session_expiry_idle_and_absolute(conn):
    sid = _server(conn)
    sess = ms.open_session(conn, sid, "ws_default", "alice", "tok1", None)
    old = ms.open_session(conn, sid, "ws_default", "alice", "tok1", None)
    conn.commit()
    h = hashlib.sha256(sess.encode()).hexdigest()
    assert ms.find_session(conn, sess, sid, "ws_default", "alice", "tok1") == {"upstream_session": None}
    conn.execute("UPDATE cc_mcp_sessions SET expires_at = NOW() - INTERVAL '1 second' WHERE session_hash = %s", (h,))
    assert ms.find_session(conn, sess, sid, "ws_default", "alice", "tok1") is None
    assert ms.touch_session(conn, sess, sid, "ws_default", "alice", "tok1") is False
    # touch never extends past created_at + 24 h
    ho = hashlib.sha256(old.encode()).hexdigest()
    conn.execute("UPDATE cc_mcp_sessions SET created_at = NOW() - INTERVAL '23 hours 59 minutes' "
                 "WHERE session_hash = %s", (ho,))
    assert ms.touch_session(conn, old, sid, "ws_default", "alice", "tok1") is True
    left = conn.execute("SELECT expires_at - NOW() FROM cc_mcp_sessions WHERE session_hash = %s", (ho,)).fetchone()[0]
    assert left.total_seconds() <= 61
    assert ms.purge_expired(conn) == 1
    assert conn.execute("SELECT COUNT(*) FROM cc_mcp_sessions").fetchone()[0] == 1


def test_open_session_validates_its_inputs(conn):
    sid = _server(conn)
    _refused(ms.open_session, conn, sid, "ws_default", "alice", "tok1", "bad id " + MARK)
    conn.rollback()
    _refused(ms.open_session, conn, sid, "ws_default", "alice", "tok1", "x" * 257)
    conn.rollback()
    _refused(ms.open_session, conn, sid, "ws_default", "", "tok1", None)
    conn.rollback()
    _refused(ms.open_session, conn, "mcp_" + "0" * 16, "ws_default", "alice", "tok1", None)
    conn.rollback()


# --- secrets and RLS -----------------------------------------------------------------------------------------------

def test_no_secret_value_is_ever_stored(conn, monkeypatch, tmp_path):
    secret = "s3cr3t-VALUE-" + MARK
    monkeypatch.setenv("CC_MCP_SECRET_GH", secret)
    monkeypatch.setenv("CC_MCP_SECRETS_DIR", str(tmp_path))
    (tmp_path / "jira.token").write_text(secret)
    a = _server(conn, "github", credential_ref="env:CC_MCP_SECRET_GH")
    b = _server(conn, "jira", credential_ref="file:jira.token", credential_header="X-Api-Key")
    d, s = _snap()
    for sid in (a, b):
        ms.observe(conn, sid, d, s, "r1", endpoint=EP)
        ms.approve(conn, sid, d, "alice")
        ms.open_session(conn, sid, "ws_default", "alice", "tok1", "up")
    conn.commit()
    assert ms.resolve_secret("env:CC_MCP_SECRET_GH") == secret and ms.resolve_secret("file:jira.token") == secret
    assert ms.resolve_secret("env:CC_DBX_GH") is None
    for t in ("cc_mcp_servers", "cc_mcp_snapshots", "cc_mcp_sessions"):
        dump = json.dumps([[str(v) for v in r] for r in conn.execute(f"SELECT * FROM {t}").fetchall()])
        assert secret not in dump, t
    assert secret not in json.dumps(ms.read_servers(conn), default=str)


ROLE = "cc_mcp_rls_role"


def test_rls_hides_another_org_s_servers_snapshots_and_sessions(conn):
    rls.ensure_schema(conn)
    for t in ("cc_mcp_servers", "cc_mcp_snapshots"):
        assert t in rls.ORG_TABLES
    assert "cc_mcp_sessions" in rls.DIRECT_TABLES
    sid_a = _server(conn, "github")
    conn.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_b', 'B')")
    conn.execute("INSERT INTO cc_catalogs (catalog_id, org_id, name) VALUES ('cat_b', 'org_b', 'B')")
    conn.execute("INSERT INTO cc_namespaces (namespace_id, catalog_id, name) VALUES ('ns_b', 'cat_b', 'B')")
    conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_b', 'org_b', 'B')")
    conn.commit()
    sid_b = ms.create_server(conn, _asset(conn, "jira", ns="ns_b"), EP, actor="alice")
    d, s = _snap()
    ms.observe(conn, sid_a, d, s, "r1", endpoint=EP)
    ms.observe(conn, sid_b, d, s, "r1", endpoint=EP)
    ms.open_session(conn, sid_a, "ws_default", "alice", "t", None)
    ms.open_session(conn, sid_b, "ws_b", "alice", "t", None)
    conn.commit()
    conn.execute(f"DROP ROLE IF EXISTS {ROLE}")
    conn.execute(f"CREATE ROLE {ROLE} NOLOGIN")
    conn.execute(f"GRANT ALL ON ALL TABLES IN SCHEMA public TO {ROLE}")
    conn.commit()
    try:
        conn.execute(f"SET ROLE {ROLE}")
        for scope, own in ((["ws_default"], sid_a), (["ws_b"], sid_b)):
            rls.set_scope(conn, scope)
            for t in ("cc_mcp_servers", "cc_mcp_snapshots", "cc_mcp_sessions"):
                assert {r[0] for r in conn.execute(f"SELECT server_id FROM {t}")} == {own}, (t, scope)
        rls.set_scope(conn, [])
        for t in ("cc_mcp_servers", "cc_mcp_snapshots", "cc_mcp_sessions"):
            assert conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0
        rls.set_scope(conn, None)
        assert conn.execute("SELECT COUNT(*) FROM cc_mcp_servers").fetchone()[0] == 2
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {ROLE}")
        conn.execute(f"DROP ROLE IF EXISTS {ROLE}")
        conn.commit()


# --- credential mode: exchange (OBO) -------------------------------------------------------------------------------

EXCH = {"style": "entra_obo", "token_endpoint": "https://login.example.com/tenant/oauth2/v2.0/token",
        "audience": "api://github-mcp", "client_id": "client-1", "secret_ref": "env:CC_MCP_SECRET_OBO"}


def test_exchange_server_requires_all_exchange_fields(conn):
    aid = _asset(conn)
    for k in EXCH:
        part = {a: b for a, b in EXCH.items() if a != k}
        with pytest.raises(ms.McpStoreError):
            ms.create_server(conn, aid, EP, actor="alice", credential_mode="exchange", exchange=part)
    with pytest.raises(ms.McpStoreError):
        ms.create_server(conn, aid, EP, actor="alice", credential_mode="exchange")
    with pytest.raises(ms.McpStoreError):
        ms.create_server(conn, aid, EP, actor="alice", credential_mode="exchange", exchange={**EXCH, "style": "x"})
    with pytest.raises(ms.McpStoreError):
        ms.create_server(conn, aid, EP, actor="alice", credential_mode="exchange",
                         exchange={**EXCH, "secret_ref": "plain-secret-value"})
    conn.rollback()
    sid = ms.create_server(conn, aid, EP, actor="alice", credential_mode="exchange", exchange=EXCH)
    conn.commit()
    row = ms.get_server(conn, sid)
    assert row["credential_mode"] == "exchange" and row["exchange_style"] == "entra_obo"
    assert row["token_endpoint"] == EXCH["token_endpoint"] and row["exchange_audience"] == "api://github-mcp"
    assert row["exchange_client_id"] == "client-1" and row["exchange_secret_ref"] == EXCH["secret_ref"]
    assert row["allow_opaque_token"] is False
    # the database refuses a half-filled exchange row too
    import psycopg
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE cc_mcp_servers SET exchange_audience = NULL WHERE server_id = %s", (sid,))
    conn.rollback()


def test_exchange_server_refuses_http_token_endpoint(conn):
    aid = _asset(conn)
    for ep in ("http://login.example.com/token", "http://127.0.0.1:9/token", "https://127.0.0.1:9/token",
               "https://u:p@login.example.com/token", "https://login.example.com/token?x=1"):
        with pytest.raises(ms.McpStoreError):
            ms.create_server(conn, aid, EP, actor="alice", credential_mode="exchange",
                             exchange={**EXCH, "token_endpoint": ep})
    conn.rollback()


def test_exchange_loopback_token_endpoint_follows_the_loopback_rule(conn, monkeypatch):
    aid = _asset(conn)
    monkeypatch.setenv("CC_MCP_ALLOW_LOOPBACK_HTTP", "1")
    sid = ms.create_server(conn, aid, EP, actor="alice", credential_mode="exchange",
                           exchange={**EXCH, "token_endpoint": "http://127.0.0.1:9/token"})
    assert ms.get_server(conn, sid)["token_endpoint"] == "http://127.0.0.1:9/token"


def test_static_server_refuses_exchange_fields(conn):
    aid = _asset(conn)
    with pytest.raises(ms.McpStoreError):
        ms.create_server(conn, aid, EP, actor="alice", exchange=EXCH)
    with pytest.raises(ms.McpStoreError):
        ms.create_server(conn, aid, EP, actor="alice", credential_mode="bogus")
    conn.rollback()
    sid = _server(conn, "jira")
    row = ms.get_server(conn, sid)
    assert row["credential_mode"] == "static" and row["exchange_style"] is None and row["token_endpoint"] is None
    with pytest.raises(ms.McpStoreError):
        ms.update_server(conn, sid, {"exchange_audience": "api://x"})
    with pytest.raises(ms.McpStoreError):
        ms.update_server(conn, sid, {"exchange": EXCH})
    conn.rollback()


def test_mode_change_marks_upstream_changed(conn):
    sid = _server(conn)
    d, s = _snap()
    ms.observe(conn, sid, d, s, "r1", endpoint=EP)
    ms.approve(conn, sid, d, "alice")
    conn.commit()
    assert ms.update_server(conn, sid, {"credential_mode": "exchange", "exchange": EXCH})
    conn.commit()
    row = ms.get_server(conn, sid)
    assert row["status"] == "pending" and row["approved_digest"] is None and row["credential_mode"] == "exchange"
    assert ms.diff(conn, sid) is None
    ms.observe(conn, sid, d, s, "r1", endpoint=EP)
    ms.approve(conn, sid, d, "alice")
    conn.commit()
    # a single exchange field change resets again
    assert ms.update_server(conn, sid, {"exchange": {**EXCH, "audience": "api://other"}})
    conn.commit()
    assert _status(conn, sid) == "pending"
    ms.observe(conn, sid, d, s, "r1", endpoint=EP)
    ms.approve(conn, sid, d, "alice")
    conn.commit()
    # an identical write changes nothing
    assert ms.update_server(conn, sid, {"exchange": {**EXCH, "audience": "api://other"}})
    assert _status(conn, sid) == "approved"
    # back to static: exchange fields cleared in the same write
    assert ms.update_server(conn, sid, {"credential_mode": "static", "exchange": None})
    conn.commit()
    row = ms.get_server(conn, sid)
    assert row["status"] == "pending" and row["credential_mode"] == "static" and row["exchange_style"] is None
    # allow_opaque_token also resets (it relaxes what the upstream is given); it needs exchange mode
    assert ms.update_server(conn, sid, {"credential_mode": "exchange", "exchange": EXCH})
    ms.observe(conn, sid, d, s, "r1", endpoint=EP)
    ms.approve(conn, sid, d, "alice")
    conn.commit()
    assert ms.update_server(conn, sid, {"allow_opaque_token": True})
    assert _status(conn, sid) == "pending" and ms.get_server(conn, sid)["allow_opaque_token"] is True


def test_exchange_columns_are_added_to_an_install_that_lacks_them(conn):
    old = _server(conn, "old")
    conn.execute("ALTER TABLE cc_mcp_servers DROP CONSTRAINT cc_mcp_servers_exchange_check")
    for c in ("credential_mode", "exchange_style", "token_endpoint", "exchange_audience", "exchange_client_id",
              "exchange_secret_ref", "allow_opaque_token"):
        conn.execute(f"ALTER TABLE cc_mcp_servers DROP COLUMN {c} CASCADE")
    conn.commit()
    store.ensure_schema(conn)
    conn.commit()
    row = ms.get_server(conn, old)  # a row that predates the columns is a static server
    assert row["credential_mode"] == "static" and row["exchange_style"] is None and row["allow_opaque_token"] is False
    sid = ms.create_server(conn, _asset(conn), EP, actor="alice", credential_mode="exchange", exchange=EXCH)
    assert ms.get_server(conn, sid)["credential_mode"] == "exchange"


def test_read_servers_carries_the_exchange_settings(conn):
    sid = _server(conn, "jira", credential_mode="exchange", exchange=EXCH, allow_opaque_token=True)
    _server(conn, "plain")
    rows = {r["name"]: r for r in ms.read_servers(conn)}
    r = rows["jira"]
    assert r["server_id"] == sid and r["credential_mode"] == "exchange" and r["exchange_style"] == "entra_obo"
    assert r["token_endpoint"] == EXCH["token_endpoint"] and r["exchange_audience"] == EXCH["audience"]
    assert r["exchange_client_id"] == "client-1" and r["exchange_secret_ref"] == EXCH["secret_ref"]
    assert r["allow_opaque_token"] is True
    assert rows["plain"]["credential_mode"] == "static" and rows["plain"]["exchange_style"] is None
    assert rows["plain"]["allow_opaque_token"] is False


def test_exchange_server_refuses_a_static_credential(conn):
    aid = _asset(conn)
    for kw in ({"credential_ref": "env:CC_MCP_SECRET_GH"},
               {"credential_ref": "env:CC_MCP_SECRET_GH", "credential_header": "X-Key"}):
        with pytest.raises(ms.McpStoreError):
            ms.create_server(conn, aid, EP, actor="alice", credential_mode="exchange", exchange=EXCH, **kw)
    conn.rollback()
    # a static server with a credential: switching to exchange needs the credential cleared in the same write
    sid = _server(conn, "jira", credential_ref="env:CC_MCP_SECRET_GH", credential_header="X-Key")
    with pytest.raises(ms.McpStoreError):
        ms.update_server(conn, sid, {"credential_mode": "exchange", "exchange": EXCH})
    assert ms.update_server(conn, sid, {"credential_mode": "exchange", "exchange": EXCH, "credential_ref": None,
                                        "credential_header": None})
    row = ms.get_server(conn, sid)
    assert row["credential_mode"] == "exchange" and row["credential_ref"] is None
    with pytest.raises(ms.McpStoreError):
        ms.update_server(conn, sid, {"credential_ref": "env:CC_MCP_SECRET_GH"})
    conn.rollback()


def test_static_server_refuses_allow_opaque_token(conn):
    with pytest.raises(ms.McpStoreError):
        ms.create_server(conn, _asset(conn), EP, actor="alice", allow_opaque_token=True)
    conn.rollback()
    sid = _server(conn, "jira")
    with pytest.raises(ms.McpStoreError):
        ms.update_server(conn, sid, {"allow_opaque_token": True})
    conn.rollback()


def test_an_unrelated_edit_does_not_revalidate_the_token_endpoint(conn, monkeypatch):
    monkeypatch.setenv("CC_MCP_ALLOW_LOOPBACK_HTTP", "1")
    sid = _server(conn, "jira", credential_mode="exchange",
                  exchange={**EXCH, "token_endpoint": "http://127.0.0.1:9/token"})
    monkeypatch.delenv("CC_MCP_ALLOW_LOOPBACK_HTTP")
    assert ms.update_server(conn, sid, {"allow_opaque_token": True})
    with pytest.raises(ms.McpStoreError):
        ms.update_server(conn, sid, {"token_endpoint": "http://127.0.0.1:9/other"})
    conn.rollback()


def test_the_token_endpoint_message_names_the_allowed_hosts_rule(conn, monkeypatch):
    monkeypatch.setenv("CC_MCP_ALLOWED_HOSTS", ".mcp.example.com")
    with pytest.raises(ms.McpStoreError, match="CC_MCP_ALLOWED_HOSTS") as e:
        ms.create_server(conn, _asset(conn), EP.replace("example.com", "x.mcp.example.com"), actor="alice",
                         credential_mode="exchange", exchange=EXCH)
    assert "login.example.com" not in str(e.value)
    conn.rollback()
