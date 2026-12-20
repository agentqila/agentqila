"""C3 R3 gateway tables and store (gateway_store.py, the `gateway_key` token kind) on a scratch Postgres database."""
import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store, gateway_store as gs, idp_store, rls, workspace_store as ws

pytestmark = requires_postgres
USERS = [("alice", "admin", True), ("bob", "viewer", True)]
LITELLM = "https://litellm.example.com"
PORTKEY = "https://gw.portkey.example.com/v1"
PORTKEY_ADMIN = "https://api.portkey.ai/v1"
MARK = "ZZMARKZZ"
GW_TABLES = ("cc_gateways", "cc_gateway_workspace_keys", "cc_gateway_keys", "cc_request_gateways",
             "cc_gateway_costs", "cc_gateway_reconciliations")


@pytest.fixture
def dsn():
    with scratch_dsn("cc_gw") as d:
        yield d


@pytest.fixture
def conn(dsn, monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    for k in ("CC_GATEWAY_ALLOWED_HOSTS", "CC_GATEWAY_ALLOW_LOOPBACK_HTTP", "CC_GATEWAY_SECRETS_DIR"):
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


def _version(c):
    return int(c.execute("SELECT version FROM cc_catalog_meta WHERE id = 1").fetchone()[0])


def _sp(c, name="gw-sp", member_of=("ws_default",)):
    pid = idp_store.create_service_principal(c, name, "alice")["principal_id"]
    for w in member_of:
        ws.set_member(c, w, pid, "user", "alice")
    c.commit()
    return pid


def _gw(c, name="lite", **kw):
    fields = {"name": name, "kind": "litellm", "base_url": LITELLM, **kw}
    gid = gs.create_gateway(c, "org_default", fields, "alice")
    c.commit()
    return gid


def _inbound(c, name="lite", **kw):
    return _gw(c, name, inbound=True, principal_id=_sp(c, name + "-sp"), **kw)


def _refused(fn, *a, match=None, **kw):
    with pytest.raises(gs.GatewayStoreError) as e:
        fn(*a, **kw)
    msg = str(e.value)
    assert MARK not in msg, msg
    if match:
        assert re.search(match, msg), msg
    return msg


def _block() -> str:
    rest = store.CATALOG_SCHEMA_SQL.split("-- C3 R3 gateways", 1)[1].split("\n", 1)[1]
    return re.split(r"\n-- C3 ", rest, maxsplit=1)[0]  # up to the next block


# --- schema --------------------------------------------------------------------------------------------------------

def test_the_block_is_additive_last_and_applying_twice_changes_nothing(conn):
    assert store.CATALOG_SCHEMA_SQL.count("-- C3 R3 gateways") == 1
    block = _block()
    assert "\n-- C3 " not in block and "\n-- R2 " not in block  # one block: no other programme block's marker inside
    assert not re.search(r"\b(ALTER|DROP|UPDATE|DELETE)\b", block, re.IGNORECASE)
    for stmt in [re.sub(r"^(--[^\n]*\n)+", "", s.strip()).strip() for s in block.split(";") if s.strip()]:  # a block may start with its comment
        assert stmt.upper().startswith(("CREATE TABLE IF NOT EXISTS", "CREATE INDEX IF NOT EXISTS",
                                        "CREATE UNIQUE INDEX IF NOT EXISTS")), stmt
    count = "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = current_schema()"
    before = conn.execute(count).fetchone()
    store.ensure_schema(conn)
    store.ensure_schema(conn)
    conn.commit()
    assert conn.execute(count).fetchone() == before
    names = {r[0] for r in conn.execute("SELECT table_name FROM information_schema.tables "
                                        "WHERE table_schema = current_schema()")}
    assert set(GW_TABLES) <= names


def test_the_g26_record_table_has_the_correlation_column(conn):
    cols = {r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns "
                                       "WHERE table_name = 'cc_request_gateways'")}
    assert {"request_id", "gateway_id", "direction", "gateway_call_id", "correlation", "provisional_cost_micros",
            "gateway_cache_hit", "relay_of", "created_at"} <= cols


# --- validation ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://litellm.example.com", "ftp://x.example.com", "https://", "https://u:p@x.example.com",
    "https://x.example.com/?q=" + MARK, "https://x.example.com/#" + MARK, "https://10.0.0.5", "https://192.168.1.1",
    "https://169.254.169.254", "https://[::ffff:127.0.0.1]", "https://2130706433", "https://localhost",
    "https://x.example.com/" + "a" * 600, "https://x.example.com/ " + MARK, None, 7])
def test_url_rule_refuses_with_a_fixed_message(conn, url):
    _refused(gs.create_gateway, conn, "org_default", {"name": "g", "kind": "litellm", "base_url": url}, "alice")
    conn.rollback()
    if url is not None:  # an absent admin_url takes the kind's default
        _refused(gs.create_gateway, conn, "org_default", {"name": "g", "kind": "portkey", "base_url": PORTKEY,
                                                          "admin_url": url}, "alice")
        conn.rollback()


def test_url_allowed_hosts_and_loopback_switch(conn, monkeypatch):
    monkeypatch.setenv("CC_GATEWAY_ALLOWED_HOSTS", ".corp.example")
    _refused(gs.create_gateway, conn, "org_default", {"name": "g", "kind": "litellm", "base_url": LITELLM}, "alice",
             match="CC_GATEWAY_ALLOWED_HOSTS")
    conn.rollback()
    assert _gw(conn, "g", base_url="https://llm.corp.example/v1").startswith("gw_")
    _refused(gs.create_gateway, conn, "org_default", {"name": "h", "kind": "litellm",
                                                      "base_url": "http://127.0.0.1:4000"}, "alice")
    conn.rollback()
    monkeypatch.setenv("CC_GATEWAY_ALLOW_LOOPBACK_HTTP", "1")
    assert _gw(conn, "h", base_url="http://127.0.0.1:4000").startswith("gw_")


def test_admin_url_defaults_per_kind(conn):
    a = gs.get_gateway(conn, _gw(conn, "lite", base_url=LITELLM + "/proxy"))
    assert a["admin_url"] == LITELLM + "/proxy"
    p = gs.get_gateway(conn, _gw(conn, "pk", kind="portkey", base_url=PORTKEY))
    assert p["admin_url"] == "https://api.portkey.ai/v1"


@pytest.mark.parametrize("ref", [
    "env:CC_GW_SECRET_" + MARK.lower(), "env:HOME", "env:CC_GATEWAY_SECRETS_DIR", "env:CC_GW_ALLOWED",
    "env:CC_MCP_SECRET_X", "file:/etc/passwd", "plain-" + MARK, "", 5])
def test_secret_ref_rule(conn, ref):
    for field in ("log_credential_ref", "default_key_ref", "assertion_secret_ref"):
        _refused(gs.create_gateway, conn, "org_default", {"name": "g", "kind": "litellm", "base_url": LITELLM,
                                                          field: ref}, "alice", match="credential reference")
        conn.rollback()


def test_secret_ref_file_inside_the_secrets_dir(conn, monkeypatch, tmp_path):
    (tmp_path / "k").write_text("v")
    _refused(gs.create_gateway, conn, "org_default", {"name": "g", "kind": "litellm", "base_url": LITELLM,
                                                      "default_key_ref": "file:k"}, "alice")
    conn.rollback()
    monkeypatch.setenv("CC_GATEWAY_SECRETS_DIR", str(tmp_path))
    gid = _gw(conn, "g", default_key_ref="file:k", log_credential_ref="env:CC_GW_SECRET_LOGS")
    assert gs.get_gateway(conn, gid)["default_key_ref"] == "file:k"
    _refused(gs.create_gateway, conn, "org_default", {"name": "h", "kind": "litellm", "base_url": LITELLM,
                                                      "default_key_ref": "file:../k"}, "alice")


def test_field_rules(conn):
    base = {"name": "g", "kind": "litellm", "base_url": LITELLM}
    cases = [
        {"name": "x\x00" + MARK}, {"name": ""}, {"kind": "kong" + MARK}, {"outbound": "yes"},
        {"outbound_credentials": "shared" + MARK}, {"inbound_identity": "header" + MARK},
        {"portkey_config_id": "pc-1"},  # Portkey only
        {"default_virtual_key_ref": "env:CC_GW_SECRET_VK"},  # Portkey only
        {"litellm_key_header_name": "bad header" + MARK}, {"litellm_key_header_name": "Host"},
        {"litellm_key_header_name": "x-cc-token"}, {"litellm_key_header_name": "content-length"},
        {"litellm_key_header_name": "a" * 65},
        {"source_cidrs": ["10.0.0.0/33"]}, {"source_cidrs": ["10.0.0.1/8" + MARK]}, {"source_cidrs": "10.0.0.0/8"},
        {"source_cidrs": ["fe80::1%eth0"]}, {"source_cidrs": ["10.0.0.0/8"] * 33}, {"source_cidrs": [7]},
        {"inbound": True},  # needs a service principal
        {"principal_id": "alice"},  # not a service principal
        {"principal_id": "sp_" + MARK},
        {"inbound_identity": "asserted"},  # needs an assertion secret
        {"unknown_field" + MARK: 1},
    ]
    for extra in cases:
        _refused(gs.create_gateway, conn, "org_default", {**base, **extra}, "alice")
        conn.rollback()
    _refused(gs.create_gateway, conn, "org_" + MARK, base, "alice")
    conn.rollback()


def test_asserted_is_refused_for_portkey(conn):
    sp = _sp(conn)
    msg = _refused(gs.create_gateway, conn, "org_default",
                   {"name": "pk", "kind": "portkey", "base_url": PORTKEY, "inbound": True, "principal_id": sp,
                    "inbound_identity": "asserted", "assertion_secret_ref": "env:CC_GW_SECRET_A"}, "alice")
    assert "portkey" in msg.lower()
    conn.rollback()
    gid = _gw(conn, "lite", inbound=True, principal_id=sp, inbound_identity="asserted",
              assertion_secret_ref="env:CC_GW_SECRET_A")
    assert gs.get_gateway(conn, gid)["inbound_identity"] == "asserted"
    pk = _gw(conn, "pk", kind="portkey", base_url=PORTKEY)
    _refused(gs.update_gateway, conn, pk, {"inbound_identity": "asserted",
                                           "assertion_secret_ref": "env:CC_GW_SECRET_A"}, "alice")


def test_cidrs_are_stored_normalised(conn):
    gid = _inbound(conn, source_cidrs=["10.1.2.3/8", "192.0.2.7", "2001:db8::1/32"])
    assert gs.get_gateway(conn, gid)["source_cidrs"] == ["10.0.0.0/8", "192.0.2.7/32", "2001:db8::/32"]


def test_litellm_key_header_name_is_stored_lowercase(conn):
    gid = _gw(conn, litellm_key_header_name="X-Team-Key")
    assert gs.get_gateway(conn, gid)["litellm_key_header_name"] == "x-team-key"
    assert gs.read_gateways(conn)["gateways"][0]["litellm_key_header_name"] == "x-team-key"


def test_names_are_unique_per_org(conn):
    _gw(conn, "lite")
    _refused(gs.create_gateway, conn, "org_default", {"name": "lite", "kind": "litellm", "base_url": LITELLM},
             "alice", match="name")
    conn.rollback()
    conn.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_b', 'B')")
    conn.commit()
    assert gs.create_gateway(conn, "org_b", {"name": "lite", "kind": "litellm", "base_url": LITELLM}, "alice")


def test_one_outbound_row_per_install_and_only_in_the_default_org(conn):
    a = _gw(conn, "a", outbound=True)
    _refused(gs.create_gateway, conn, "org_default", {"name": "b", "kind": "litellm", "base_url": LITELLM,
                                                      "outbound": True}, "alice", match="outbound")
    conn.rollback()
    b = _gw(conn, "b")
    _refused(gs.update_gateway, conn, b, {"outbound": True}, "alice", match="outbound")
    conn.rollback()
    conn.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_b', 'B')")
    conn.commit()
    gs.update_gateway(conn, a, {"outbound": False}, "alice")
    conn.commit()
    _refused(gs.create_gateway, conn, "org_b", {"name": "c", "kind": "litellm", "base_url": LITELLM,
                                                "outbound": True}, "alice", match="outbound")
    conn.rollback()
    assert gs.update_gateway(conn, b, {"outbound": True}, "alice") is True
    conn.commit()
    # the partial unique index is the backstop even for a direct write
    import psycopg
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("UPDATE cc_gateways SET outbound = TRUE WHERE gateway_id = %s", (a,))
    conn.rollback()


# --- writes, versions and withdrawals --------------------------------------------------------------------------------

def test_withdrawing_writes_bump_the_epoch_and_notify(conn):
    import psycopg
    sp = _sp(conn)
    gid = _gw(conn, inbound=True, principal_id=sp, source_cidrs=["10.0.0.0/8"])
    withdrawing = [
        {"source_cidrs": ["10.1.0.0/16"]},  # narrowing
        {"source_cidrs": []},  # any source: widening, no withdrawal (checked below)
        {"inbound_identity": "user_token"},  # mode change
        {"outbound_credentials": "client"},  # mode change
        {"inbound": False},  # disable inbound
        {"base_url": "https://other.example.com"},
        {"default_key_ref": "env:CC_GW_SECRET_K"},
    ]
    with psycopg.connect(conn.test_dsn, autocommit=True) as listener:
        listener.execute("LISTEN cc_auth")
        for change in withdrawing:
            e0, v0 = _epoch(conn), _version(conn)
            assert gs.update_gateway(conn, gid, change, "alice") is True
            conn.commit()
            assert _version(conn) == v0 + 1, change
            if change == {"source_cidrs": []}:
                assert _epoch(conn) == e0, change
                continue
            assert _epoch(conn) == e0 + 1, change
            notes = list(listener.notifies(timeout=2, stop_after=1))
            assert notes and notes[0].channel == "cc_auth" and notes[0].payload == str(e0 + 1), change
        # a rename and a widening do not withdraw
        e0 = _epoch(conn)
        gs.update_gateway(conn, gid, {"name": "renamed"}, "alice")
        gs.update_gateway(conn, gid, {"inbound": True}, "alice")
        conn.commit()
        assert _epoch(conn) == e0
        assert gs.update_gateway(conn, gid, {"name": "renamed"}, "alice") is False
        # delete withdraws
        e0 = _epoch(conn)
        assert gs.delete_gateway(conn, gid, "alice") is True
        conn.commit()
        assert _epoch(conn) == e0 + 1
        assert gs.get_gateway(conn, gid) is None
        assert gs.delete_gateway(conn, gid, "alice") is False


def test_a_rolled_back_write_neither_bumps_nor_notifies(conn):
    import psycopg
    gid = _inbound(conn)
    e0 = _epoch(conn)
    with psycopg.connect(conn.test_dsn, autocommit=True) as listener:
        listener.execute("LISTEN cc_auth")
        gs.update_gateway(conn, gid, {"inbound": False}, "alice")
        conn.rollback()
        assert list(listener.notifies(timeout=0.5, stop_after=1)) == []
    assert _epoch(conn) == e0


def test_update_refuses_unknown_ids_and_fields(conn):
    gid = _gw(conn)
    assert gs.update_gateway(conn, "gw_" + "0" * 16, {"name": "x"}, "alice") is False
    _refused(gs.update_gateway, conn, gid, {"gateway_id": "gw_x"}, "alice")
    conn.rollback()
    _refused(gs.update_gateway, conn, gid, {"org_id": "org_b"}, "alice")
    conn.rollback()
    _refused(gs.update_gateway, conn, gid, {}, "alice")
    conn.rollback()
    assert gs.get_gateway(conn, "nope") is None


# --- workspace keys ------------------------------------------------------------------------------------------------

def test_workspace_keys_crud_and_withdrawal(conn):
    gid = _gw(conn, "pk", kind="portkey", base_url=PORTKEY, outbound=True)
    e0 = _epoch(conn)
    gs.set_workspace_key(conn, gid, "ws_default", "env:CC_GW_SECRET_TEAM_A", "env:CC_GW_SECRET_VK_A", "alice")
    conn.commit()
    assert _epoch(conn) == e0  # a new key takes nothing away
    assert gs.list_workspace_keys(conn, gid) == [{"gateway_id": gid, "workspace_id": "ws_default",
                                                  "key_ref": "env:CC_GW_SECRET_TEAM_A",
                                                  "virtual_key_ref": "env:CC_GW_SECRET_VK_A"}]
    gs.set_workspace_key(conn, gid, "ws_default", "env:CC_GW_SECRET_TEAM_B", None, "alice")
    conn.commit()
    assert _epoch(conn) == e0 + 1  # a replaced key withdraws
    assert gs.remove_workspace_key(conn, gid, "ws_default", "alice") is True
    conn.commit()
    assert _epoch(conn) == e0 + 2
    assert gs.remove_workspace_key(conn, gid, "ws_default", "alice") is False
    _refused(gs.set_workspace_key, conn, gid, "ws_default", "env:HOME", None, "alice")
    conn.rollback()
    _refused(gs.set_workspace_key, conn, gid, "ws_" + MARK, "env:CC_GW_SECRET_X", None, "alice")
    conn.rollback()
    _refused(gs.set_workspace_key, conn, "gw_" + "0" * 16, "ws_default", "env:CC_GW_SECRET_X", None, "alice")
    conn.rollback()
    lite = _gw(conn, "lite")
    _refused(gs.set_workspace_key, conn, lite, "ws_default", "env:CC_GW_SECRET_X", "env:CC_GW_SECRET_VK", "alice")
    conn.rollback()
    conn.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_b', 'B')")
    conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_b', 'org_b', 'B')")
    conn.commit()
    _refused(gs.set_workspace_key, conn, gid, "ws_b", "env:CC_GW_SECRET_X", None, "alice")


# --- gateway keys (token kind gateway_key) ---------------------------------------------------------------------------

def test_gateway_key_issue_lifetime_and_cap(conn):
    gid = _inbound(conn)
    k1 = gs.issue_gateway_key(conn, gid, "ws_default", "key one", "alice")
    conn.commit()
    assert k1["token"].startswith("ccwt_") and k1["token_id"] in k1["token"]
    exp = datetime.fromisoformat(k1["expires_at"])
    assert timedelta(days=29) < exp - datetime.now(timezone.utc) <= timedelta(days=30)
    row = conn.execute("SELECT kind, principal_id, token_hash FROM cc_workspace_tokens WHERE token_id = %s",
                       (k1["token_id"],)).fetchone()
    assert row[0] == "gateway_key" and row[1] == gs.get_gateway(conn, gid)["principal_id"]
    assert row[2] != k1["token"] and k1["token"] not in json.dumps([str(v) for v in row])
    k2 = gs.issue_gateway_key(conn, gid, "ws_default", "key two", "alice", expires_days=90)
    conn.commit()
    _refused(gs.issue_gateway_key, conn, gid, "ws_default", "key three", "alice", match="2 live")
    conn.rollback()
    keys = gs.list_gateway_keys(conn, gid)
    assert {k["token_id"] for k in keys} == {k1["token_id"], k2["token_id"]}
    assert all("token" not in k and "token_hash" not in k for k in keys)
    # rotation: revoke one, a new one fits
    e0 = _epoch(conn)
    assert gs.revoke_gateway_key(conn, gid, k1["token_id"], "alice") is True
    conn.commit()
    assert _epoch(conn) == e0 + 1
    assert gs.revoke_gateway_key(conn, gid, k1["token_id"], "alice") is False
    gs.issue_gateway_key(conn, gid, "ws_default", "key three", "alice")
    conn.commit()
    for days in (0, 91, -1, True, "30"):
        _refused(gs.issue_gateway_key, conn, gid, "ws_default", "k", "alice", expires_days=days)
        conn.rollback()


def test_gateway_key_needs_an_inbound_capable_gateway_and_its_org(conn):
    plain = _gw(conn, "plain")
    _refused(gs.issue_gateway_key, conn, plain, "ws_default", "k", "alice", match="service principal")
    conn.rollback()
    _refused(gs.issue_gateway_key, conn, "gw_" + "0" * 16, "ws_default", "k", "alice")
    conn.rollback()
    gid = _inbound(conn)
    _refused(gs.issue_gateway_key, conn, gid, "ws_" + MARK, "k", "alice")
    conn.rollback()
    other = _inbound(conn, "other")
    k = gs.issue_gateway_key(conn, other, "ws_default", "k", "alice")
    conn.commit()
    assert gs.revoke_gateway_key(conn, gid, k["token_id"], "alice") is False  # not this gateway's key


def test_the_generic_token_api_cannot_mint_a_gateway_key(conn):
    sp = _sp(conn)
    with pytest.raises(ws.WorkspaceWriteError):
        ws.create_token(conn, "ws_default", sp, "t", 30, None, actor="alice", kind="gateway_key")
    conn.rollback()
    assert "gateway_key" in ws.TOKEN_KINDS


def test_token_facts_carry_the_token_kind_and_gateway(conn):
    gid = _inbound(conn)
    k = gs.issue_gateway_key(conn, gid, "ws_default", "k", "alice")
    conn.commit()
    f = ws.token_facts(conn, k["token_id"])
    assert f["token_kind"] == "gateway_key" and f["gateway_id"] == gid and f["kind"] == "service_principal"
    t = ws.create_token(conn, "ws_default", "bob", "t", 30, None, actor="bob")
    conn.commit()
    f = ws.token_facts(conn, t["token_id"])
    assert f["token_kind"] == "workspace_token" and f["gateway_id"] is None


def test_principal_change_and_delete_revoke_the_gateway_s_keys(conn):
    gid = _inbound(conn)
    k = gs.issue_gateway_key(conn, gid, "ws_default", "k", "alice")
    conn.commit()
    gs.update_gateway(conn, gid, {"principal_id": _sp(conn, "new-sp")}, "alice")
    conn.commit()
    assert ws.token_facts(conn, k["token_id"])["facts"]["revoked"] is True
    k2 = gs.issue_gateway_key(conn, gid, "ws_default", "k2", "alice")
    gs.set_workspace_key(conn, gid, "ws_default", "env:CC_GW_SECRET_A", None, "alice")
    conn.commit()
    gs.delete_gateway(conn, gid, "alice")
    conn.commit()
    assert ws.token_facts(conn, k2["token_id"])["facts"]["revoked"] is True
    assert ws.token_facts(conn, k2["token_id"])["gateway_id"] is None
    assert conn.execute("SELECT COUNT(*) FROM cc_gateway_workspace_keys").fetchone()[0] == 0


def test_inbound_cannot_drop_its_principal(conn):
    gid = _inbound(conn)
    _refused(gs.update_gateway, conn, gid, {"principal_id": None}, "alice", match="service principal")


# --- snapshot, records, costs, reconciliations ------------------------------------------------------------------------

def test_read_gateways_has_refs_never_values(conn, monkeypatch):
    secret = "s3cr3t-" + MARK
    monkeypatch.setenv("CC_GW_SECRET_K", secret)
    gid = _gw(conn, outbound=True, default_key_ref="env:CC_GW_SECRET_K")
    gs.set_workspace_key(conn, gid, "ws_default", "env:CC_GW_SECRET_K", None, "alice")
    conn.commit()
    snap = gs.read_gateways(conn)
    assert snap["gateways"][0]["default_key_ref"] == "env:CC_GW_SECRET_K"
    assert snap["gateways"][0]["workspace_keys"] == {"ws_default": {"key_ref": "env:CC_GW_SECRET_K",
                                                                    "virtual_key_ref": None}}
    assert secret not in json.dumps(snap, default=str)
    assert gs.resolve_secret("env:CC_GW_SECRET_K") == secret
    assert gs.resolve_secret("env:HOME") is None


def test_record_request_gateways_keeps_valid_rows_only(conn):
    gid = _gw(conn)
    rows = [
        {"request_id": "req-1", "gateway_id": gid, "direction": "outbound", "gateway_call_id": "call-1",
         "correlation": "merged", "provisional_cost_micros": 1234, "gateway_cache_hit": False},
        {"request_id": "req-2", "gateway_id": gid, "direction": "inbound", "relay_of": "req-1"},
        {"request_id": "req-3", "gateway_id": gid, "direction": "sideways"},
        {"request_id": "x" * 65, "gateway_id": gid, "direction": "outbound"},
        {"request_id": "req-4", "gateway_id": gid, "direction": "outbound", "correlation": "trusted"},
        {"request_id": "req-5", "gateway_id": gid, "direction": "outbound", "provisional_cost_micros": -1},
        "not a dict",
    ]
    assert gs.record_request_gateways(conn, rows) == 2
    assert gs.record_request_gateways(conn, rows[:1]) == 0  # once per request
    conn.commit()
    got = {r["request_id"]: r for r in gs.read_request_gateways(conn, gid)}
    assert set(got) == {"req-1", "req-2"}
    assert got["req-1"]["merged_metadata"] is True and got["req-1"]["correlation"] == "merged"
    assert got["req-2"]["merged_metadata"] is False and got["req-2"]["correlation"] == "none"
    assert got["req-2"]["relay_of"] == "req-1"


def _gw_row(i, **kw):
    return {"gw_id": f"row-{i}", "call_id": f"call-{i}", "cc_request_id": f"req-{i}", "model": "claude-sonnet-5-5",
            "input_tokens": 100, "cache_read_tokens": 10, "cache_write_tokens": 5, "output_tokens": 20,
            "cost_micros": 1500, "cache_hit": False, "at_ms": 1_790_000_000_000 + i, **kw}


def test_costs_upsert_match_and_read(conn):
    gid = _gw(conn)
    assert gs.upsert_gateway_costs(conn, gid, [_gw_row(1), _gw_row(2), {"gw_id": "bad"}]) == 2
    assert gs.upsert_gateway_costs(conn, gid, [_gw_row(1, cost_micros=1600)]) == 1
    conn.commit()
    rows = {r["gw_id"]: r for r in gs.read_gateway_costs(conn, gid)}
    assert rows["row-1"]["cost_micros"] == 1600 and rows["row-2"]["matched_request_id"] is None
    gs.set_cost_matches(conn, gid, [{"gw_id": "row-1", "matched_request_id": "req-1", "class": None},
                                    {"gw_id": "row-2", "matched_request_id": None, "class": "price_mismatch"}])
    _refused(gs.set_cost_matches, conn, gid, [{"gw_id": "row-1", "class": "made_up" + MARK}])
    conn.rollback()
    gs.set_cost_matches(conn, gid, [{"gw_id": "row-1", "matched_request_id": "req-1", "class": None}])
    conn.commit()
    um = gs.read_gateway_costs(conn, gid, unmatched_only=True)
    assert [r["gw_id"] for r in um] == ["row-2"]
    start = datetime.fromtimestamp(1_790_000_000.0015, timezone.utc)
    assert [r["gw_id"] for r in gs.read_gateway_costs(conn, gid, start=start)] == ["row-2"]
    # an errored row (no cost) is kept with its error code
    assert gs.upsert_gateway_costs(conn, gid, [_gw_row(3, cost_micros=None, error="currency")]) == 1
    conn.commit()
    r3 = [r for r in gs.read_gateway_costs(conn, gid) if r["gw_id"] == "row-3"][0]
    assert r3["cost_micros"] is None and r3["error"] == "currency"


def test_reconciliations_record_and_read_with_a_size_bound(conn):
    gid = _gw(conn)
    t0 = datetime(2026, 10, 22, 10, tzinfo=timezone.utc)
    rid = gs.record_reconciliation(conn, gid, "outbound", t0, t0 + timedelta(minutes=15), {"cc_micros": 10},
                                   {"price_mismatch": 1}, [{"gw_id": "row-1"}], "drift", None)
    conn.commit()
    assert rid.startswith("gr_")
    got = gs.list_reconciliations(conn, gid)
    assert got[0]["run_id"] == rid and got[0]["verdict"] == "drift" and got[0]["discrepancies"] == [{"gw_id": "row-1"}]
    assert gs.last_window_end(conn, gid, "outbound") == t0 + timedelta(minutes=15)
    assert gs.last_window_end(conn, gid, "inbound") is None
    big = [{"gw_id": "x" * 1000}] * 300
    _refused(gs.record_reconciliation, conn, gid, "outbound", t0, t0, {}, {}, big, "ok", None, match="256 KiB")
    conn.rollback()
    _refused(gs.record_reconciliation, conn, gid, "outbound", t0, t0, {}, {}, [], "fine" + MARK, None)
    conn.rollback()
    _refused(gs.record_reconciliation, conn, gid, "sideways", t0, t0, {}, {}, [], "ok", None)
    conn.rollback()
    _refused(gs.record_reconciliation, conn, gid, "outbound", t0 + timedelta(1), t0, {}, {}, [], "ok", None)
    conn.rollback()
    rid2 = gs.record_reconciliation(conn, gid, "outbound", t0, t0, {}, {}, [], "unknown", "log_pull_failed")
    conn.commit()
    assert gs.list_reconciliations(conn, gid)[0]["error"] == "log_pull_failed" and rid2


def _bulk_runs(conn, gid, n, end, step_minutes=15):
    """`n` runs ending `end`, `end - step`, ... (one INSERT), each with a discrepancy list."""
    conn.execute("""INSERT INTO cc_gateway_reconciliations (run_id, gateway_id, direction, window_start, window_end,
                    totals, classes, discrepancies, verdict, error)
                    SELECT 'gr_' || lpad(to_hex(i), 16, '0'), %(g)s, 'outbound',
                           %(e)s - make_interval(mins => %(s)s * i + %(s)s), %(e)s - make_interval(mins => %(s)s * i),
                           '{}'::jsonb, '{}'::jsonb, '[{"gw_id": "row"}]'::jsonb, 'ok', NULL
                    FROM generate_series(0, %(n)s - 1) AS i""", {"g": gid, "e": end, "s": step_minutes, "n": n})
    conn.commit()


def test_reconciliations_in_a_window_are_filtered_in_sql_capped_and_flagged(conn):
    gid = _gw(conn)
    end = datetime.now(timezone.utc).replace(microsecond=0)
    _bulk_runs(conn, gid, 700, end, step_minutes=60)  # 700 h: about 29 days
    since = end - timedelta(days=10)
    rows, truncated = gs.reconciliations_since(conn, gid, since, limit=1000)
    assert len(rows) == 241 and truncated is False  # window_end >= since: 240 h back, inclusive
    assert rows[0]["window_end"] > rows[-1]["window_end"]  # newest window first
    assert "discrepancies" not in rows[0]
    rows, truncated = gs.reconciliations_since(conn, gid, end - timedelta(days=30), limit=1000)
    assert len(rows) == 700 and truncated is False  # more than 500
    rows, truncated = gs.reconciliations_since(conn, gid, None, limit=100)
    assert len(rows) == 100 and truncated is True
    rows, _ = gs.reconciliations_since(conn, gid, since, limit=5, discrepancies=True)
    assert rows[0]["discrepancies"] == [{"gw_id": "row"}]
    assert gs.reconciliations_since(conn, "gw_" + "0" * 16, None, limit=5) == ([], False)


def test_retention_purges_gateway_records_after_90_days(conn):
    from context_compiler.metrics.postgres import purge_old_rows
    gid = _gw(conn)
    gs.record_request_gateways(conn, [{"request_id": "old", "gateway_id": gid, "direction": "outbound"},
                                      {"request_id": "new", "gateway_id": gid, "direction": "outbound"}])
    conn.execute("UPDATE cc_request_gateways SET created_at = NOW() - INTERVAL '91 days' WHERE request_id = 'old'")
    gs.upsert_gateway_costs(conn, gid, [_gw_row(1)])
    conn.execute("UPDATE cc_gateway_costs SET at = NOW() - INTERVAL '91 days'")
    t = datetime.now(timezone.utc)
    gs.record_reconciliation(conn, gid, "outbound", t, t, {}, {}, [], "ok", None)
    conn.execute("UPDATE cc_gateway_reconciliations SET created_at = NOW() - INTERVAL '89 days'")
    conn.commit()
    out = purge_old_rows(conn, 365)  # a longer general retention still drops gateway rows at 90 days
    assert out["cc_request_gateways"] == 1 and out["cc_gateway_costs"] == 1
    assert out["cc_gateway_reconciliations"] == 0
    assert [r["request_id"] for r in gs.read_request_gateways(conn, gid)] == ["new"]


# --- secrets and RLS -----------------------------------------------------------------------------------------------

def test_no_secret_value_is_ever_stored(conn, monkeypatch, tmp_path):
    secret = "s3cr3t-VALUE-" + MARK
    monkeypatch.setenv("CC_GW_SECRET_KEY", secret)
    monkeypatch.setenv("CC_GATEWAY_SECRETS_DIR", str(tmp_path))
    (tmp_path / "assert.key").write_text(secret)
    sp = _sp(conn)
    gid = _gw(conn, outbound=True, default_key_ref="env:CC_GW_SECRET_KEY", log_credential_ref="file:assert.key",
              inbound=True, principal_id=sp, inbound_identity="asserted", assertion_secret_ref="file:assert.key")
    gs.set_workspace_key(conn, gid, "ws_default", "env:CC_GW_SECRET_KEY", None, "alice")
    k = gs.issue_gateway_key(conn, gid, "ws_default", "k", "alice")
    gs.record_request_gateways(conn, [{"request_id": "r", "gateway_id": gid, "direction": "outbound"}])
    gs.upsert_gateway_costs(conn, gid, [_gw_row(1)])
    conn.commit()
    for t in GW_TABLES + ("cc_workspace_tokens",):
        dump = json.dumps([[str(v) for v in r] for r in conn.execute(f"SELECT * FROM {t}").fetchall()])
        assert secret not in dump and k["token"] not in dump, t
    assert secret not in json.dumps([gs.read_gateways(conn), gs.list_gateways(conn), gs.list_gateway_keys(conn, gid)],
                                    default=str)


ROLE = "cc_gw_rls_role"


def test_rls_hides_another_org_s_gateway_rows(conn):
    rls.ensure_schema(conn)
    for t in ("cc_gateways", "cc_gateway_keys", "cc_request_gateways", "cc_gateway_costs",
              "cc_gateway_reconciliations"):
        assert t in rls.ORG_TABLES, t
    assert "cc_gateway_workspace_keys" in rls.DIRECT_TABLES
    conn.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_b', 'B')")
    conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_b', 'org_b', 'B')")
    conn.commit()
    t0 = datetime.now(timezone.utc)
    own = {}
    for org, wsid in (("org_default", "ws_default"), ("org_b", "ws_b")):
        sp = _sp(conn, "sp-" + org, member_of=(wsid,))
        gid = gs.create_gateway(conn, org, {"name": "g", "kind": "litellm", "base_url": LITELLM, "inbound": True,
                                            "principal_id": sp}, "alice")
        gs.set_workspace_key(conn, gid, wsid, "env:CC_GW_SECRET_K", None, "alice")
        gs.issue_gateway_key(conn, gid, wsid, "k", "alice")
        gs.record_request_gateways(conn, [{"request_id": "r-" + org, "gateway_id": gid, "direction": "inbound"}])
        gs.upsert_gateway_costs(conn, gid, [_gw_row(1)])
        gs.record_reconciliation(conn, gid, "inbound", t0, t0, {}, {}, [], "ok", None)
        own[wsid] = gid
    conn.commit()
    tables = ("cc_gateways", "cc_gateway_workspace_keys", "cc_gateway_keys", "cc_request_gateways",
              "cc_gateway_costs", "cc_gateway_reconciliations")
    conn.execute(f"DROP ROLE IF EXISTS {ROLE}")
    conn.execute(f"CREATE ROLE {ROLE} NOLOGIN")
    conn.execute(f"GRANT ALL ON ALL TABLES IN SCHEMA public TO {ROLE}")
    conn.commit()
    try:
        conn.execute(f"SET ROLE {ROLE}")
        for wsid, gid in own.items():
            rls.set_scope(conn, [wsid])
            for t in tables:
                assert {r[0] for r in conn.execute(f"SELECT gateway_id FROM {t}")} == {gid}, (t, wsid)
        rls.set_scope(conn, [])
        for t in tables:
            assert conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0, t
        rls.set_scope(conn, None)
        assert conn.execute("SELECT COUNT(*) FROM cc_gateways").fetchone()[0] == 2
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {ROLE}")
        conn.execute(f"DROP ROLE IF EXISTS {ROLE}")
        conn.commit()


# --- fix round 1 ---------------------------------------------------------------------------------------------------

def test_a_withdrawal_is_never_blocked_by_a_tightened_environment(conn, monkeypatch, tmp_path):
    (tmp_path / "k").write_text("v")
    monkeypatch.setenv("CC_GATEWAY_SECRETS_DIR", str(tmp_path))
    gid = _inbound(conn, outbound=True, default_key_ref="file:k", source_cidrs=["10.0.0.0/8"])
    monkeypatch.setenv("CC_GATEWAY_ALLOWED_HOSTS", ".elsewhere.example")
    monkeypatch.delenv("CC_GATEWAY_SECRETS_DIR")
    for change in ({"inbound": False}, {"outbound": False}, {"source_cidrs": ["10.1.0.0/16"]},
                   {"outbound_credentials": "client"}, {"name": "renamed"}):
        e0 = _epoch(conn)
        assert gs.update_gateway(conn, gid, change, "alice") is True, change
        conn.commit()
        assert _epoch(conn) == (e0 if "name" in change else e0 + 1), change
    # a field that is itself being set still meets the current environment
    _refused(gs.update_gateway, conn, gid, {"base_url": "https://other.example.com"}, "alice")
    conn.rollback()
    _refused(gs.update_gateway, conn, gid, {"default_key_ref": "file:k"}, "alice")
    conn.rollback()


def test_ipv4_mapped_networks_are_stored_as_ipv4(conn):
    gid = _inbound(conn, source_cidrs=["::ffff:10.0.0.0/104", "::ffff:192.0.2.7", "::fffe:0:0/95"])
    assert gs.get_gateway(conn, gid)["source_cidrs"] == ["10.0.0.0/8", "192.0.2.7/32", "::fffe:0:0/95"]
    e0 = _epoch(conn)
    gs.update_gateway(conn, gid, {"source_cidrs": ["10.0.0.0/8", "::ffff:192.0.2.7/128", "::fffe:0:0/95"]}, "alice")
    conn.commit()
    assert _epoch(conn) == e0  # the same networks: nothing narrowed
    gs.update_gateway(conn, gid, {"source_cidrs": ["::ffff:10.1.0.0/112", "192.0.2.7", "::fffe:0:0/95"]}, "alice")
    conn.commit()
    assert _epoch(conn) == e0 + 1  # 10/8 -> 10.1/16: narrowed


def test_the_live_key_cap_holds_across_concurrent_issues(conn):
    import threading

    import psycopg
    gid = _inbound(conn)
    gs.issue_gateway_key(conn, gid, "ws_default", "k1", "alice")
    conn.commit()
    gs.issue_gateway_key(conn, gid, "ws_default", "k2", "alice")  # not committed: holds the gateway row
    result = {}

    def other():
        with psycopg.connect(conn.test_dsn) as c2:
            try:
                result["key"] = gs.issue_gateway_key(c2, gid, "ws_default", "k3", "bob")
                c2.commit()
            except gs.GatewayStoreError as e:
                result["error"] = str(e)
    t = threading.Thread(target=other)
    t.start()
    t.join(1.0)
    assert t.is_alive()  # waiting on the gateway row lock
    conn.commit()
    t.join(10)
    assert result == {"error": "at most 2 live keys per gateway"}
    assert len([k for k in gs.list_gateway_keys(conn, gid) if k["status"] == "active"]) == 2


def test_a_kind_change_resets_admin_url_unless_it_is_given(conn):
    gid = _gw(conn, "g", base_url=LITELLM)
    gs.update_gateway(conn, gid, {"kind": "portkey", "base_url": PORTKEY}, "alice")
    conn.commit()
    assert gs.get_gateway(conn, gid)["admin_url"] == PORTKEY_ADMIN
    gs.update_gateway(conn, gid, {"kind": "litellm", "base_url": LITELLM}, "alice")
    conn.commit()
    assert gs.get_gateway(conn, gid)["admin_url"] == LITELLM
    gs.update_gateway(conn, gid, {"kind": "portkey", "base_url": PORTKEY,
                                  "admin_url": "https://logs.example.com/v1"}, "alice")
    conn.commit()
    assert gs.get_gateway(conn, gid)["admin_url"] == "https://logs.example.com/v1"


def test_inbound_principal_reads_active_memberships_direct_and_through_groups(conn):
    wa = ws.create_workspace(conn, "Alpha", "", [], None, [], [], False, "alice")
    wb = ws.create_workspace(conn, "Beta", "", [], None, [], [], False, "alice")
    wc = ws.create_workspace(conn, "Gamma", "", [], None, [], [], False, "alice")
    ws.set_member(conn, wa, "bob", "user", "alice")
    grp = ws.create_group(conn, "crew", "alice")
    ws.add_group_member(conn, grp, "bob", "alice")
    ws.set_member(conn, wb, grp, "user", "alice")
    ws.set_member(conn, wc, "bob", "user", "alice")
    ws.update_workspace(conn, wc, "alice", status="archived")
    conn.commit()
    p = gs.inbound_principal(conn, "bob")
    assert p["kind"] == "user" and p["status"] == "active"
    assert p["member_of"] == sorted(p["member_of"]) and {wa, wb} <= set(p["member_of"])
    assert wc not in p["member_of"]
    assert {m["workspace"] for m in p["memberships"]} == set(p["member_of"])  # archived workspaces left out
    assert p["groups"] == [grp]
    assert gs.inbound_principal(conn, "nobody") is None
    assert gs.inbound_principal(conn, None) is None


def test_outside_cc_class_and_the_grown_check_on_an_older_table(conn):
    conn.execute("ALTER TABLE cc_gateway_costs DROP CONSTRAINT cc_gateway_costs_class_check")
    conn.execute("""ALTER TABLE cc_gateway_costs ADD CONSTRAINT cc_gateway_costs_class_check CHECK (class IN
                    ('gateway_cache_hit', 'unpriced', 'model_mismatch', 'token_mismatch', 'price_mismatch'))""")
    conn.commit()
    store.ensure_schema(conn)  # the idempotent re-add grows the list
    store.ensure_schema(conn)
    conn.commit()
    gid = _gw(conn)
    row = {"gw_id": "g1", "model": "m", "input_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0,
           "output_tokens": 1, "cost_micros": 5, "cache_hit": False, "at_ms": 1_700_000_000_000}
    assert gs.upsert_gateway_costs(conn, gid, [row]) == 1
    assert gs.set_cost_matches(conn, gid, [{"gw_id": "g1", "matched_request_id": None, "class": "outside_cc"}]) == 1
    conn.commit()
    assert [c["class"] for c in gs.read_gateway_costs(conn, gid)] == ["outside_cc"]
    defs = [d for (d,) in conn.execute("""SELECT pg_get_constraintdef(oid) FROM pg_constraint
                                          WHERE conname = 'cc_gateway_costs_class_check'""")]
    assert len(defs) == 1 and "outside_cc" in defs[0]
