"""C3 R3 identity tables and store on a scratch Postgres database."""
import re

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store, idp, idp_store as ids, workspace_store as ws

pytestmark = requires_postgres
USERS = [("alice", "admin", True), ("bob", "operator", True)]


@pytest.fixture
def dsn():
    with scratch_dsn("cc_idp") as d:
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


def _ws(c, name):
    wid = ws.create_workspace(c, name, "", [], None, [], [], False, "alice")
    c.commit()
    return wid


def _block() -> str:
    return store.CATALOG_SCHEMA_SQL.split("-- C3 R3 identity", 1)[1].split("\n", 1)[1]


def _count(c):
    return c.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = current_schema()").fetchone()


def test_the_block_is_additive_and_applying_twice_changes_nothing(conn):
    block = _block()
    # the block runs to the end of the schema, where later tracks append `ALTER TABLE .. ADD COLUMN IF NOT EXISTS` (additive)
    assert not re.search(r"\b(DROP|UPDATE|DELETE)\b", block, re.IGNORECASE)
    assert not re.search(r"\bALTER\b(?!\s+TABLE\s+\w+\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS)", block, re.IGNORECASE)
    for stmt in [s.strip() for s in block.split(";") if s.strip() and not s.strip().startswith("--")]:
        assert (stmt.upper().startswith(("CREATE TABLE IF NOT EXISTS", "CREATE INDEX IF NOT EXISTS"))
                or re.match(r"ALTER TABLE \w+ ADD COLUMN IF NOT EXISTS ", stmt, re.IGNORECASE)
                or (stmt.startswith("INSERT") and stmt.endswith("DO NOTHING"))), stmt
    before = _count(conn)
    store.ensure_schema(conn)
    conn.commit()
    assert _count(conn) == before
    assert conn.execute("SELECT COUNT(*) FROM cc_idp_settings").fetchone()[0] == 1


def test_settings_never_return_the_secret_value(conn):
    s = ids.get_settings(conn)
    assert s["sso_enabled"] is False and s["provider_name"] == "entra"
    ids.put_settings(conn, {"issuer": "https://login.example/t/v2.0", "client_id": "abc",
                            "client_secret_ref": "env:CC_OIDC_SECRET", "sso_enabled": True}, "alice",
                    admins=["alice"])
    s = ids.get_settings(conn)
    assert s["issuer"].startswith("https://") and s["sso_enabled"] is True
    assert s["client_secret_ref"] == "env:CC_OIDC_SECRET"  # a reference, not a secret
    with pytest.raises(ws.WorkspaceWriteError):
        ids.put_settings(conn, {"bogus": 1}, "alice")


@pytest.mark.parametrize("issuer", ["http://127.0.0.1:8080", "http://127.5.6.7/t", "http://localhost:9/x",
                                    "http://[::1]:7000", "https://login.example/t/v2.0", ""])
def test_issuer_https_or_loopback_http_is_accepted(conn, issuer):
    ids.put_settings(conn, {"issuer": issuer}, "alice")
    assert ids.get_settings(conn)["issuer"] == issuer


@pytest.mark.parametrize("issuer", ["http://login.example/t", "http://10.0.0.1", "http://localhost.evil.example",
                                    "http://127.0.0.1.evil.example", "ftp://127.0.0.1", "127.0.0.1",
                                    "http://user@login.example", "http:///nohost"])
def test_issuer_plain_http_is_refused_off_loopback(conn, issuer):
    with pytest.raises(ws.WorkspaceWriteError):
        ids.put_settings(conn, {"issuer": issuer}, "alice")


def _user_in_group(c, uname, gname):
    gid = ws.create_group(c, gname, "alice")
    pid = ids.upsert_idp_user(c, "entra", "oid-" + uname, uname, uname, uname + "@x", True)
    ws.add_group_member(c, gid, pid, "alice")
    c.commit()
    return gid, pid


def test_recompute_adds_removes_only_mapping_owned_and_keeps_hand_added(conn):
    w1, w2 = _ws(conn, "One"), _ws(conn, "Two")
    gid, pid = _user_in_group(conn, "dana", "Finance")
    ids.set_group_mapping(conn, gid, w1, "user", "alice")
    ws.set_member(conn, w2, pid, "user", "alice")  # hand-added
    conn.commit()
    out = ids.recompute_principal(conn, pid)
    assert out["added"] == 1 and out["removed"] == 0 and out["role"] == "viewer"
    row = conn.execute("SELECT ws_role, added_by FROM cc_workspace_members WHERE workspace_id=%s AND principal_id=%s",
                       (w1, pid)).fetchone()
    assert row == ("operator", "mapping:" + gid)  # `user` is the legacy role name, stored as operator
    # a mapping onto the hand-added workspace does not take the row over
    ids.set_group_mapping(conn, gid, w2, "user", "alice")
    ids.recompute_principal(conn, pid)
    assert conn.execute("SELECT added_by FROM cc_workspace_members WHERE workspace_id=%s AND principal_id=%s",
                        (w2, pid)).fetchone()[0] == "alice"
    ws.remove_group_member(conn, gid, pid, "alice")
    e0 = _epoch(conn)
    out = ids.recompute_principal(conn, pid)
    assert out["removed"] == 1
    assert _epoch(conn) == e0 + 1
    assert conn.execute("SELECT 1 FROM cc_workspace_members WHERE workspace_id=%s AND principal_id=%s",
                        (w1, pid)).fetchone() is None
    assert conn.execute("SELECT 1 FROM cc_workspace_members WHERE workspace_id=%s AND principal_id=%s",
                        (w2, pid)).fetchone() is not None
    assert ids.recompute_principal(conn, pid) == {"added": 0, "removed": 0, "changed": 0, "role": "viewer"}


def test_highest_role_wins_and_role_change_is_recorded(conn):
    w1 = _ws(conn, "One")
    g1, pid = _user_in_group(conn, "erin", "G1")
    g2 = ws.create_group(conn, "G2", "alice")
    ws.add_group_member(conn, g2, pid, "alice")
    ids.set_group_mapping(conn, g1, w1, "user", "alice")
    ids.set_group_mapping(conn, g2, w1, "admin", "alice")
    ids.set_org_role_mapping(conn, g1, "operator", "alice")
    ids.set_org_role_mapping(conn, g2, "admin", "alice")
    v0 = _version(conn)
    out = ids.recompute_principal(conn, pid)
    assert out["role"] == "admin" and out["added"] == 1
    assert _version(conn) > v0
    assert conn.execute("SELECT ws_role FROM cc_workspace_members WHERE workspace_id=%s AND principal_id=%s",
                        (w1, pid)).fetchone()[0] == "admin"
    ids.set_group_mapping(conn, g2, w1, "user", "alice")
    out = ids.recompute_principal(conn, pid)
    assert out["changed"] == 1 and out["added"] == 0
    ids.remove_group_mapping(conn, g2, w1)
    ids.remove_org_role_mapping(conn, g2)
    assert len(ids.list_group_mappings(conn)) == 1 and len(ids.list_org_role_mappings(conn)) == 1


def test_recompute_group_covers_every_member(conn):
    w1 = _ws(conn, "One")
    gid, _p1 = _user_in_group(conn, "fay", "G")
    p2 = ids.upsert_idp_user(conn, "entra", "oid-gus", "gus", "gus", "g@x", True)
    ws.add_group_member(conn, gid, p2, "alice")
    ids.set_group_mapping(conn, gid, w1, "user", "alice")
    assert ids.recompute_group(conn, gid) == {_p1: "viewer", p2: "viewer"}
    assert conn.execute("SELECT COUNT(*) FROM cc_workspace_members WHERE workspace_id = %s", (w1,)).fetchone()[0] == 2


def test_upsert_idp_user_collision_suffix_and_stability(conn):
    a = ids.upsert_idp_user(conn, "entra", "11111111-aaaa", "zed", "Zed", "z@x", True)
    assert a == "zed"
    assert ids.upsert_idp_user(conn, "entra", "11111111-aaaa", "zed2", "Zed", "z@x", True) == "zed"
    b = ids.upsert_idp_user(conn, "entra", "22222222-bbbb", "zed", "Other Zed", "z2@x", True)
    assert b == "zed.22222222"
    row = conn.execute("SELECT kind, source, external_id, status FROM cc_principals WHERE principal_id = %s",
                       (b,)).fetchone()
    assert row == ("user", "entra", "22222222-bbbb", "active")
    # a local user named alice is never matched by name
    assert ids.upsert_idp_user(conn, "entra", "33333333-cc", "alice", "A", "a@x", True) == "alice.33333333"


def test_collision_id_is_url_safe_and_within_64(conn):
    long_name = "n" * 64
    a = ids.upsert_idp_user(conn, "entra", "44444444-dd", long_name, "N", None, True)
    assert a == long_name
    b = ids.upsert_idp_user(conn, "entra", "AbCd-EF99-xyz", long_name, "N2", None, True)
    assert b == "n" * 55 + ".abcdef99" and len(b) == 64
    assert re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", b) and "#" not in b


def test_disable_revokes_tokens_and_bumps_the_epoch(conn):
    w1 = _ws(conn, "One")
    pid = ids.upsert_idp_user(conn, "entra", "oid-h", "hank", "Hank", "h@x", True)
    ws.set_member(conn, w1, pid, "user", "alice")
    ws.create_token(conn, w1, pid, "a", None)
    ws.create_token(conn, w1, pid, "b", None)
    conn.commit()
    e0 = _epoch(conn)
    assert ids.set_principal_active(conn, pid, False, "scim") is True
    assert _epoch(conn) > e0
    n = conn.execute("SELECT COUNT(*) FROM cc_workspace_tokens WHERE principal_id=%s AND revoked_at IS NULL",
                     (pid,)).fetchone()[0]
    assert n == 0
    assert conn.execute("SELECT status FROM cc_principals WHERE principal_id=%s", (pid,)).fetchone()[0] == "disabled"
    assert ids.set_principal_active(conn, pid, False, "scim") is False
    assert ids.set_principal_active(conn, pid, True, "scim") is True


def test_scim_token_rotates_and_checks_by_hash(conn):
    t1 = ids.create_scim_token(conn, "alice")
    assert re.fullmatch(r"scim_[A-Za-z0-9_-]{43}", t1)
    assert ids.scim_token_ok(conn, t1) is True
    t2 = ids.create_scim_token(conn, "alice")
    assert ids.scim_token_ok(conn, t1) is False and ids.scim_token_ok(conn, t2) is True
    assert ids.scim_token_ok(conn, "scim_nope") is False and ids.scim_token_ok(conn, "") is False
    stored = conn.execute("SELECT token_hash FROM cc_scim_tokens WHERE revoked_at IS NULL").fetchone()[0]
    assert stored == idp.secret_hash(t2)


def test_service_principal_credential_is_checked_by_hash_and_revocable(conn):
    sp = ids.create_service_principal(conn, "ci-bot", "alice")
    assert re.fullmatch(r"sp_[0-9a-f]{12}", sp["principal_id"])
    assert re.fullmatch(r"ccsp_[0-9a-f]{16}", sp["client_id"])
    cred = ids.service_credential(conn, sp["client_id"])
    assert cred["principal_id"] == sp["principal_id"]
    assert idp.secret_check(sp["client_secret"], cred["secret_hash"]) is True
    assert idp.secret_check("wrong", cred["secret_hash"]) is False
    assert sp["client_secret"] not in str(cred)
    kind = conn.execute("SELECT kind FROM cc_principals WHERE principal_id=%s", (sp["principal_id"],)).fetchone()[0]
    assert kind == "service_principal"
    e0 = _epoch(conn)
    ids.revoke_service_credential(conn, sp["client_id"], "alice")
    assert ids.service_credential(conn, sp["client_id"]) is None
    assert _epoch(conn) > e0
    assert ids.service_credential(conn, "ccsp_unknown") is None


def _age_poll(conn):
    conn.execute("UPDATE cc_device_codes SET last_poll_at = NOW() - interval '10 seconds' "
                 "WHERE last_poll_at IS NOT NULL")


def test_device_code_lifecycle_slow_down_expiry_and_single_use(conn):
    w1 = _ws(conn, "One")
    d = ids.create_device_code(conn)
    assert re.fullmatch(r"[BCDFGHJKLMNPQRSTVWXZ]{4}-[BCDFGHJKLMNPQRSTVWXZ]{4}", d["user_code"])
    assert d["expires_in"] == 600 and d["interval"] == 5
    assert conn.execute("SELECT COUNT(*) FROM cc_device_codes WHERE device_code_hash=%s",
                        (idp.secret_hash(d["device_code"]),)).fetchone()[0] == 1
    assert ids.poll_device_code(conn, d["device_code"]) == {"status": "pending"}
    assert ids.poll_device_code(conn, d["device_code"]) == {"status": "slow_down"}
    _age_poll(conn)
    assert ids.approve_device_code(conn, d["user_code"], "bob", w1) is True
    assert ids.approve_device_code(conn, d["user_code"], "bob", w1) is False  # no longer pending
    assert ids.poll_device_code(conn, d["device_code"]) == {"status": "approved", "principal_id": "bob",
                                                            "workspace_id": w1}
    _age_poll(conn)
    assert ids.poll_device_code(conn, d["device_code"]) == {"status": "used"}
    d2 = ids.create_device_code(conn)
    ids.deny_device_code(conn, d2["user_code"])
    assert ids.poll_device_code(conn, d2["device_code"]) == {"status": "denied"}
    d3 = ids.create_device_code(conn)
    conn.execute("UPDATE cc_device_codes SET expires_at = NOW() - interval '1 second' WHERE user_code = %s",
                 (d3["user_code"],))
    assert ids.poll_device_code(conn, d3["device_code"]) == {"status": "expired_token"}
    assert ids.approve_device_code(conn, d3["user_code"], "bob", w1) is False
    assert ids.poll_device_code(conn, "nonsense") == {"status": "invalid_grant"}


def test_device_code_is_redeemed_once_across_connections(dsn, conn):
    import psycopg
    w1 = _ws(conn, "One")
    d = ids.create_device_code(conn)
    ids.approve_device_code(conn, d["user_code"], "bob", w1)
    conn.commit()
    results = []
    for _ in range(3):
        with psycopg.connect(dsn) as c:
            c.execute("UPDATE cc_device_codes SET last_poll_at = NULL")
            results.append(ids.poll_device_code(c, d["device_code"])["status"])
            c.commit()
    assert results.count("approved") == 1 and results.count("used") == 2


class _RaceConn:
    """Delegates to a real connection; right before the first DELETE/UPDATE of a membership it runs `hook`."""
    def __init__(self, conn, hook):
        self._c, self._hook, self._done = conn, hook, False

    def execute(self, sql, *a, **k):
        if not self._done and re.match(r"\s*(DELETE FROM|UPDATE) cc_workspace_members", sql):
            self._done = True
            self._hook(self._c)
        return self._c.execute(sql, *a, **k)


def test_recompute_cannot_delete_a_row_that_became_hand_added_meanwhile(conn):
    w1 = _ws(conn, "One")
    gid, pid = _user_in_group(conn, "ivy", "G")
    ids.set_group_mapping(conn, gid, w1, "user", "alice")
    ids.recompute_principal(conn, pid)
    ws.remove_group_member(conn, gid, pid, "alice")
    conn.commit()

    def hand_add(c):
        c.execute("UPDATE cc_workspace_members SET added_by = 'alice' WHERE workspace_id = %s AND principal_id = %s",
                  (w1, pid))

    out = ids.recompute_principal(_RaceConn(conn, hand_add), pid)
    assert out["removed"] == 0
    assert conn.execute("SELECT added_by FROM cc_workspace_members WHERE workspace_id=%s AND principal_id=%s",
                        (w1, pid)).fetchone()[0] == "alice"


def test_a_core_error_changes_no_memberships(conn, monkeypatch):
    w1 = _ws(conn, "One")
    gid, pid = _user_in_group(conn, "jon", "G")
    ids.set_group_mapping(conn, gid, w1, "user", "alice")
    ids.recompute_principal(conn, pid)
    ids.remove_group_mapping(conn, gid, w1)  # a healthy recompute would now remove the membership
    conn.commit()
    monkeypatch.setattr(idp, "handle", lambda op, **f: {"ok": False, "error": "engine_error"})
    e0 = _epoch(conn)
    with pytest.raises(ws.WorkspaceWriteError):
        ids.recompute_principal(conn, pid)
    with pytest.raises(ws.WorkspaceWriteError):
        ids.recompute_group(conn, gid)
    assert _epoch(conn) == e0
    assert conn.execute("SELECT COUNT(*) FROM cc_workspace_members WHERE workspace_id=%s AND principal_id=%s",
                        (w1, pid)).fetchone()[0] == 1


def test_concurrent_first_sign_in_returns_the_same_principal(dsn, conn):
    import threading
    import time
    import psycopg
    out = {}
    started = threading.Event()

    def first():
        with psycopg.connect(dsn) as c:
            out["a"] = ids.upsert_idp_user(c, "entra", "oid-race", "kim", "Kim", "k@x", True)
            started.set()
            time.sleep(0.6)  # hold the transaction open so the other insert has to wait on it
            c.commit()

    def second():
        started.wait()
        with psycopg.connect(dsn) as c:
            out["b"] = ids.upsert_idp_user(c, "entra", "oid-race", "kim", "Kim", "k@x", True)
            c.commit()

    ts = [threading.Thread(target=first), threading.Thread(target=second)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    assert out == {"a": "kim", "b": "kim"}
    assert conn.execute("SELECT COUNT(*) FROM cc_principals WHERE source='entra' AND external_id='oid-race'"
                        ).fetchone()[0] == 1


def test_concurrent_scim_rotations_leave_one_active_token(dsn, conn):
    import threading
    import psycopg
    errs = []

    def rotate():
        try:
            with psycopg.connect(dsn) as c:
                ids.create_scim_token(c, "alice")
                c.commit()
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    ts = [threading.Thread(target=rotate) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    assert not errs
    assert conn.execute("SELECT COUNT(*) FROM cc_scim_tokens WHERE revoked_at IS NULL").fetchone()[0] == 1


def test_break_glass(conn):
    assert ids.is_break_glass(conn, "alice") is False
    ids.set_break_glass(conn, "alice", True, "alice")
    assert ids.is_break_glass(conn, "alice") is True
    ids.set_break_glass(conn, "alice", False, "alice")
    assert ids.is_break_glass(conn, "alice") is False


def test_user_attrs_keep_the_idp_user_name_and_email(conn):
    a = ids.upsert_idp_user(conn, "entra", "oid-attr-1", "kim", "Kim", "kim@x.example", True)
    b = ids.upsert_idp_user(conn, "entra", "oid-attr-2", "kim", "Kim New", None, True)
    assert (a, b) == ("kim", "kim.oidattr2")
    rows = dict(conn.execute("SELECT principal_id, user_name FROM cc_idp_user_attrs").fetchall())
    assert rows == {"kim": "kim", "kim.oidattr2": "kim"}  # the IdP's userName, not the collision id
    # a later sign-in refreshes them; an email of None keeps the stored one
    assert ids.upsert_idp_user(conn, "entra", "oid-attr-1", "kim.renamed", "Kim", None, True) == "kim"
    assert conn.execute("SELECT user_name, email FROM cc_idp_user_attrs WHERE principal_id='kim'").fetchone() == (
        "kim.renamed", "kim@x.example")
    ids.clear_user_email(conn, "kim")
    assert conn.execute("SELECT email FROM cc_idp_user_attrs WHERE principal_id='kim'").fetchone()[0] is None
    with pytest.raises(ws.WorkspaceWriteError):
        ids.set_user_attrs(conn, "kim", "", None)


def test_delete_idp_group_cleans_up_and_recomputes(conn):
    w1 = _ws(conn, "One")
    gid, pid = _user_in_group(conn, "olga", "Del")
    ids.set_group_mapping(conn, gid, w1, "user", "alice")
    ids.set_org_role_mapping(conn, gid, "operator", "alice")
    ids.recompute_group(conn, gid)
    assert conn.execute("SELECT COUNT(*) FROM cc_workspace_members WHERE principal_id=%s AND workspace_id=%s",
                        (pid, w1)).fetchone()[0] == 1
    assert ids.delete_idp_group(conn, gid, "scim") == {pid: "viewer"}  # the former members, recomputed
    assert conn.execute("SELECT COUNT(*) FROM cc_principals WHERE principal_id=%s", (gid,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM cc_workspace_members WHERE principal_id=%s AND workspace_id=%s",
                        (pid, w1)).fetchone()[0] == 0
    with pytest.raises(ws.WorkspaceWriteError):
        ids.delete_idp_group(conn, gid, "scim")


# ── fix round 1 ──

@pytest.mark.parametrize("ref", ["env:CC_METRICS_DSN", "CC_OIDC_SECRET", "file:/etc/hosts", "env:cc_oidc_x",
                                 "env:CC_OIDC_", "/etc/hosts"])
def test_secret_ref_outside_the_rules_is_refused(conn, ref, monkeypatch, tmp_path):
    monkeypatch.setenv("CC_OIDC_SECRETS_DIR", str(tmp_path))
    with pytest.raises(ws.WorkspaceWriteError):
        ids.put_settings(conn, {"client_secret_ref": ref}, "alice")


def test_secret_ref_file_must_stay_inside_the_secrets_dir(conn, monkeypatch, tmp_path):
    d = tmp_path / "s"
    d.mkdir()
    monkeypatch.delenv("CC_OIDC_SECRETS_DIR", raising=False)
    with pytest.raises(ws.WorkspaceWriteError):  # no CC_OIDC_SECRETS_DIR: no files at all
        ids.put_settings(conn, {"client_secret_ref": "file:" + str(d / "c")}, "alice")
    monkeypatch.setenv("CC_OIDC_SECRETS_DIR", str(d))
    with pytest.raises(ws.WorkspaceWriteError):
        ids.put_settings(conn, {"client_secret_ref": "file:" + str(d / ".." / "c")}, "alice")
    ids.put_settings(conn, {"client_secret_ref": "file:" + str(d / "c")}, "alice")
    ids.put_settings(conn, {"client_secret_ref": "env:CC_OIDC_CLIENT_SECRET"}, "alice")


def test_sso_cannot_be_enabled_with_no_break_glass_account(conn):
    full = {"issuer": "https://i.example", "client_id": "c", "client_secret_ref": "env:CC_OIDC_S", "sso_enabled": True}
    with pytest.raises(ws.WorkspaceWriteError, match="no_break_glass"):
        ids.put_settings(conn, full, "alice")
    with pytest.raises(ws.WorkspaceWriteError, match="no_break_glass"):
        ids.put_settings(conn, full, "alice", admins=["not a valid name!"])
    assert ids.get_settings(conn)["sso_enabled"] is False
    ids.put_settings(conn, full, "alice", admins=["alice"])
    assert ids.is_break_glass(conn, "alice")


def test_sso_cannot_be_enabled_half_configured(conn):
    with pytest.raises(ws.WorkspaceWriteError):
        ids.put_settings(conn, {"sso_enabled": True}, "alice")
    with pytest.raises(ws.WorkspaceWriteError):
        ids.put_settings(conn, {"issuer": "https://i.example", "client_id": "c", "sso_enabled": True}, "alice")
    ids.put_settings(conn, {"issuer": "https://i.example", "client_id": "c", "client_secret_ref": "env:CC_OIDC_S",
                            "sso_enabled": True}, "alice", admins=["alice"])
    with pytest.raises(ws.WorkspaceWriteError):  # nor emptied while on
        ids.put_settings(conn, {"client_id": ""}, "alice")


def test_provider_and_issuer_are_fixed_once_principals_use_them(conn):
    ids.put_settings(conn, {"issuer": "https://i.example", "provider_name": "entra"}, "alice")
    ids.upsert_idp_user(conn, "entra", "oid-1", "zed", "Zed", None, True)
    for change in ({"provider_name": "okta"}, {"issuer": "https://other.example"}):
        with pytest.raises(ws.WorkspaceWriteError, match="provider_in_use"):
            ids.put_settings(conn, change, "alice")
    ids.put_settings(conn, {"client_id": "still-fine"}, "alice")


def test_mirror_users_never_touches_a_non_local_principal(conn):
    pid = ids.upsert_idp_user(conn, "entra", "oid-m", "mira", "Mira", None, True)
    ids.set_principal_active(conn, pid, False, "scim")
    ws.mirror_users(conn, [(pid, "viewer", True)], complete=False)
    ws.mirror_users(conn, [("alice", "admin", True)], complete=True)
    assert conn.execute("SELECT status FROM cc_principals WHERE principal_id = %s", (pid,)).fetchone()[0] == "disabled"


def test_sso_needs_a_break_glass_account_that_is_an_active_admin(conn):
    full = {"issuer": "https://i.example", "client_id": "c", "client_secret_ref": "env:CC_OIDC_S", "sso_enabled": True}
    ids.set_break_glass(conn, "viewer1", True, "alice")  # a break-glass account that is not an admin
    with pytest.raises(ws.WorkspaceWriteError, match="no_break_glass"):
        ids.put_settings(conn, full, "alice", admins=[])
    ids.put_settings(conn, full, "alice", admins=["alice"])  # the admin is marked too
    assert ids.is_break_glass(conn, "alice") and ids.get_settings(conn)["sso_enabled"] is True


# ── final fix wave: ids from a sanitised hint, the raw userName kept, local names never taken ──────────────────

def test_the_principal_id_comes_from_a_sanitised_hint_and_the_raw_user_name_is_kept(conn):
    upn = "o'brien+test@contoso.com"
    pid = ids.upsert_idp_user(conn, "entra", "oid-raw-1", upn, "O", None, True)
    assert pid == re.sub(r"[^A-Za-z0-9_.@-]", "_", upn) and re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", pid)
    assert conn.execute("SELECT user_name FROM cc_idp_user_attrs WHERE principal_id = %s", (pid,)).fetchone()[0] == upn
    long_upn = "x" * 85 + "@contoso.com"  # 97 characters
    pid2 = ids.upsert_idp_user(conn, "entra", "oid-raw-2", long_upn, "L", None, True)
    assert len(pid2) <= 64
    assert conn.execute("SELECT user_name FROM cc_idp_user_attrs WHERE principal_id = %s",
                        (pid2,)).fetchone()[0] == long_upn
    assert ids.username_hint("grp_admins") == "u_grp_admins" and ids.username_hint("..") == "user"


def test_a_taken_name_gets_the_collision_suffix(conn):
    pid = ids.upsert_idp_user(conn, "entra", "99999999-ee", "lena", "Lena", None, True,
                              taken=lambda n: n == "lena")  # an unmirrored local dashboard account
    assert pid == "lena.99999999"


def test_keep_attrs_sets_user_name_and_email_only_when_none_are_stored(conn):
    pid = ids.upsert_idp_user(conn, "entra", "oid-keep", "Kai.Upn@contoso.com", "Kai", "jxc@jjckfye.lev", True)
    ids.upsert_idp_user(conn, "entra", "oid-keep", "kai_signin_hint", "Kai", "other@x", True, keep_attrs=True)
    assert conn.execute("SELECT user_name, email FROM cc_idp_user_attrs WHERE principal_id = %s",
                        (pid,)).fetchone() == ("Kai.Upn@contoso.com", "jxc@jjckfye.lev")
    p2 = ids.upsert_idp_user(conn, "entra", "oid-keep-2", "jit-only", "J", "j@x", True, keep_attrs=True)
    assert conn.execute("SELECT user_name, email FROM cc_idp_user_attrs WHERE principal_id = %s",
                        (p2,)).fetchone() == ("jit-only", "j@x")
