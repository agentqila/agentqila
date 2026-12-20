"""Workspace Protection settings: privacy mode, content storage and debug logs for one workspace. Strictest level wins
(Rust resolve_levels); the route GET/PUT /api/settings/protection (read / config, WORKSPACE scope, audit first,
install_forbids, encryption_key_missing, closed body); the proxy narrowing an off flag per workspace. Fakes only."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import _core, privacy_mode as pm, protection_settings as ps  # noqa: E402
from context_compiler.dashboard import access, scope, server  # noqa: E402
from context_compiler.dashboard.auth import create_token  # noqa: E402

URL = "/api/settings/protection"
FLOOR = {"privacy_mode": "standard", "content_storage": "on", "debug_logs": "off", "known": True}


def test_core_resolves_strictest_with_source():
    assert _core.protection_resolve("privacy_mode", ["encrypted", None, "standard"]) == (
        "encrypted", 0, "encrypted", True, ["encrypted", "sealed"])
    assert _core.protection_resolve("content_storage", ["on", None, "off"])[:2] == ("off", 2)
    with pytest.raises(ValueError):
        _core.protection_resolve("debug_logs", ["maybe"])


def test_view_names_where_each_value_comes_from():
    v = ps.view_from("w1", FLOOR, None, {"privacy_mode": "sealed", "content_storage": None, "debug_logs": "on",
                                          "updated_at": None, "updated_by": None}, key=False, can_edit=True)
    f = v["fields"]
    assert (f["privacy_mode"]["effective"], f["privacy_mode"]["source"]) == ("sealed", "this_workspace")
    assert (f["content_storage"]["effective"], f["content_storage"]["source"]) == ("on", "install_floor")
    assert f["debug_logs"] == {**f["debug_logs"], "effective": "off", "source": "install_floor", "raised": True,
                               "allowed": ["off"]}
    assert v["encryption_key_present"] is False and v["edit_privilege"] == "config"
    assert "key" not in {k for k in v if k != "encryption_key_present"}


def test_validate_is_closed_and_refuses_below_floor_and_encrypted_without_key():
    nul = {"privacy_mode": None, "content_storage": None, "debug_logs": None}
    assert ps.validate(dict(nul), FLOOR, None, key=False) == nul
    with pytest.raises(ps.ProtectionError) as e:
        ps.validate({}, FLOOR, None, key=False)
    assert e.value.code == "all_fields_required"
    full = {"privacy_mode": None, "content_storage": None, "debug_logs": None}
    for bad in ({**full, "privacy_mode": "redacted"}, {**full, "content_storage": True}, {**full, "encryption_key": "ab" * 32}):
        with pytest.raises(ps.ProtectionError) as e:
            ps.validate(bad, FLOOR, None, key=True)
        assert e.value.code == "invalid settings"
    with pytest.raises(ps.ProtectionError) as e:
        ps.validate({**full, "debug_logs": "on"}, FLOOR, None, key=True)
    assert e.value.code == "install_forbids"
    with pytest.raises(ps.ProtectionError) as e:
        ps.validate({**full, "privacy_mode": "standard"}, FLOOR, "encrypted", key=True)  # the org raised the minimum
    assert e.value.code == "install_forbids"
    with pytest.raises(ps.ProtectionError) as e:
        ps.validate({**full, "privacy_mode": "encrypted"}, FLOOR, None, key=False)
    assert e.value.code == "encryption_key_missing"
    assert ps.validate({**full, "privacy_mode": "encrypted"}, FLOOR, None, key=True)["privacy_mode"] == "encrypted"


def test_workspace_limits_only_narrow_and_keep_the_last_known():
    rows = {"w1": {"store_content": False, "debug_logs": True}, "w2": {"debug_logs": False}}
    ps.set_settings_source(lambda: rows)
    try:
        assert ps.workspace_limits("w1") == {"store_content": False}
        assert ps.workspace_limits("w3") == {}
        assert ps.workspace_limits(None) == {"store_content": False, "debug_logs": False}
        ps._at = 0.0
        ps.set_settings_source.__globals__["_source"] = lambda: (_ for _ in ()).throw(RuntimeError("db down"))
        assert ps.workspace_limits("w1") == {"store_content": False}  # last known kept
    finally:
        ps.set_settings_source(None)


def test_env_floor_and_org_row_combine_strictest(monkeypatch):
    class C:
        def execute(self, *a):
            class R:
                def fetchall(self):
                    return [("org", "standard")]
            return R()
    monkeypatch.setenv("CC_PRIVACY_MODE", "encrypted")
    assert pm.read_settings(C())[0] == "encrypted"  # an org row looser than the install floor never lowers it


def test_route_permissions_and_scope():
    assert access.ROUTE_PERMISSIONS[("GET", URL)] == "read"
    assert access.ROUTE_PERMISSIONS[("PUT", URL)] == "config"
    assert scope.ROUTE_SCOPES[("GET", URL)] == scope.WORKSPACE
    assert scope.ROUTE_SCOPES[("PUT", URL)] == scope.WORKSPACE


class FakeDB:
    read_only = False

    def __init__(self):
        self.org, self.ws, self.saved = None, {"privacy_mode": None, "content_storage": None, "debug_logs": None,
                                               "updated_at": None, "updated_by": None}, []

    audit_ok = True
    audits: list = []

    def log_audit(self, **kw):
        if not self.audit_ok:
            raise RuntimeError("audit down")
        self.audits.append((kw["action"], kw["resource_id"], kw.get("detail", "")))

    def protection_rows(self, workspace):
        return self.org, dict(self.ws)

    def protection_save(self, workspace, override, actor):
        self.saved.append((workspace, override, actor))
        self.ws.update(override, updated_by=actor)


def _client(monkeypatch, db, role="admin", audit_ok=True):
    db.audit_ok, db.audits = audit_ok, []
    audits = db.audits
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": True, "recording": {
        "store_content": True, "debug_log": False}})
    monkeypatch.delenv("CC_PRIVACY_MODE", raising=False)
    monkeypatch.delenv("CC_ENCRYPTION_KEY", raising=False)
    app = server.create_app("")
    c = TestClient(app, raise_server_exceptions=False)
    if role == "admin":
        c.headers["Authorization"] = "Bearer " + create_token("test", role)
    else:
        from _dash import make_user
        c.headers["Authorization"] = "Bearer " + make_user(app, role).token
    return c, audits


def test_get_shows_effective_source_floor_and_key(monkeypatch):
    c, _ = _client(monkeypatch, FakeDB())
    j = c.get(URL).json()
    assert j["workspace_id"] == "ws_default" and j["can_edit"] is True
    assert j["fields"]["content_storage"]["install_floor"] == "on"
    assert j["fields"]["debug_logs"]["allowed"] == ["off"]
    assert j["encryption_key_present"] is False


def test_put_audits_first_then_saves_and_refuses_bad_input(monkeypatch):
    db = FakeDB()
    c, audits = _client(monkeypatch, db)
    r = c.put(URL, json={"privacy_mode": "sealed", "content_storage": "off", "debug_logs": None})
    assert r.status_code == 200, r.text
    assert audits and audits[0][0] == "protection_settings_change" and db.saved
    assert r.json()["fields"]["privacy_mode"]["source"] == "this_workspace"
    e = c.put(URL, json={"privacy_mode": "encrypted", "content_storage": None, "debug_logs": None})
    assert e.status_code == 422 and e.json()["error"] == "encryption_key_missing"
    assert c.put(URL, json={"privacy_mode": None, "content_storage": None, "debug_logs": "on"}).json()["error"] == "install_forbids"
    assert c.put(URL, json={"secret": "x"}).status_code == 422
    assert c.put(URL, json=["x"]).status_code == 400
    assert len(db.saved) == 1
    reverted = c.put(URL, json={"privacy_mode": None, "content_storage": None, "debug_logs": None})
    assert reverted.json()["fields"]["privacy_mode"]["source"] == "install_floor"


def test_put_without_audit_changes_nothing(monkeypatch):
    db = FakeDB()
    c, _ = _client(monkeypatch, db, audit_ok=False)
    assert c.put(URL, json={"privacy_mode": "sealed", "content_storage": None, "debug_logs": None}).status_code == 503
    assert not db.saved


def test_viewer_cannot_save_and_get_says_so(monkeypatch):
    db = FakeDB()
    c, _ = _client(monkeypatch, db, role="viewer")
    assert c.get(URL).json()["can_edit"] is False
    assert c.put(URL, json={"privacy_mode": "sealed", "content_storage": None, "debug_logs": None}).status_code == 403
    assert not db.saved


def test_proxy_client_limits_narrow_by_the_workspace_override():
    import proxy_session
    proxy = proxy_session.load_proxy("cc_protection_limits")

    class T:
        client_resolution = None
        identity = {"workspace": "w1", "unattributed": False}
    ps.set_settings_source(lambda: {"w1": {"store_content": False, "debug_logs": False}, "w2": {"store_content": True}})
    try:
        lim = proxy._client_limits(T())
        assert lim["store_content"] is False and lim["debug_logs"] is False and lim["level_cap"] is None
        T.identity = {"workspace": "w2", "unattributed": False}
        assert proxy._client_limits(T())["store_content"] is True  # `on` never turns storage on by itself
        assert proxy._NO_CLIENT_LIMITS["store_content"] is True  # the shared default is never mutated
    finally:
        ps.set_settings_source(None)


from _scratch_pg import requires_postgres  # noqa: E402


@requires_postgres
def test_store_round_trip_on_postgres_is_additive_and_proxy_reads_it():
    import psycopg
    from _scratch_pg import scratch_dsn
    from context_compiler.metrics.postgres import PostgresSink
    with scratch_dsn("cc_prot") as dsn:
        PostgresSink(dsn, pool_size=1).close()
        with psycopg.connect(dsn) as conn:
            pm.ensure_schema(conn)
            pm.ensure_schema(conn)  # idempotent
            ps.save(conn, "w1", {"privacy_mode": "sealed", "content_storage": "off", "debug_logs": None}, "alice")
            conn.commit()
            org, row = ps.read_rows(conn, "w1")
            assert (org, row["privacy_mode"], row["content_storage"], row["debug_logs"], row["updated_by"]) == (
                None, "sealed", "off", None, "alice")
            assert ps.read_flags(conn) == {"w1": {"store_content": False}}
            assert pm.read_settings(conn)[1] == {"w1": "sealed"}  # the proxy's existing privacy resolver sees it
            ps.save(conn, "w1", {"privacy_mode": None, "content_storage": None, "debug_logs": None}, "alice")
            conn.commit()
            assert pm.read_settings(conn)[1] == {} and ps.read_flags(conn) == {}


# shared-mode workspace resolution is tested through the real guard: test_settings_workspace_scope_pg.py


def test_body_must_carry_all_three_fields(monkeypatch):
    db = FakeDB()
    c, _ = _client(monkeypatch, db)
    r = c.put(URL, json={"privacy_mode": "sealed"})
    assert r.status_code == 422 and r.json()["error"] == "all_fields_required" and not db.saved


def test_proxy_fails_closed_before_any_read():
    ps.set_settings_source(lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    try:
        assert ps.workspace_limits("w1") == {"store_content": False, "debug_logs": False}
    finally:
        ps.set_settings_source(None)


def test_a_hanging_read_never_stalls_requests():
    import threading, time as _t
    gate = threading.Event()
    calls = []

    def slow():
        calls.append(1)
        if len(calls) > 1:
            gate.wait(5)
        return {"w1": {"store_content": False}}
    ps.set_settings_source(slow)
    try:
        assert ps.workspace_limits("w1") == {"store_content": False}
        ps._at = 0.0  # expire: the next call must refresh in the background and answer from the last known
        t0 = _t.monotonic()
        assert ps.workspace_limits("w1") == {"store_content": False}
        assert ps.workspace_limits("w2") == {}
        assert _t.monotonic() - t0 < 0.5
    finally:
        gate.set()
        ps.set_settings_source(None)


def test_org_floor_below_the_install_floor_is_refused(monkeypatch):
    class C:
        def execute(self, *a):
            class R:
                def fetchall(self):
                    return []
            return R()
    monkeypatch.setenv("CC_PRIVACY_MODE", "encrypted")
    with pytest.raises(pm.PrivacyChangeError) as e:
        pm.preview_change(C(), scope="org", requested="standard")
    assert (e.value.code, e.value.status) == ("below_install_floor", 409)


def test_status_reports_reading_ok_failed_and_start_is_background():
    import threading, time as _t
    gate = threading.Event()

    def slow():
        gate.wait(5)
        return {}
    ps.set_settings_source(slow)
    try:
        assert ps.status()["state"] == "reading"
        t0 = _t.monotonic()
        ps.prime()  # the first read at proxy start runs in the background
        assert _t.monotonic() - t0 < 0.5
        assert ps.workspace_limits("w1") == {"store_content": False, "debug_logs": False}  # closed while reading
        assert _t.monotonic() - t0 < 0.5
        gate.set()
        for _ in range(50):
            if ps.status()["state"] == "ok":
                break
            _t.sleep(0.05)
        st = ps.status()
        assert st["state"] == "ok" and st["last_ok_age_s"] is not None
        assert ps.workspace_limits("w1") == {}
    finally:
        gate.set()
        ps.set_settings_source(None)
    ps.set_settings_source(lambda: (_ for _ in ()).throw(RuntimeError("down")))
    try:
        ps.workspace_limits("w1")
        assert ps.status() == {"state": "failed", "last_ok_age_s": None}
    finally:
        ps.set_settings_source(None)


def test_proxy_status_carries_the_protection_state():
    import proxy_session
    proxy = proxy_session.load_proxy("cc_protection_status")
    assert set(proxy._recording_status()["protection"]) == {"state", "last_ok_age_s"}


def test_get_lists_what_each_client_profile_runs_under(monkeypatch):
    from context_compiler import client_profiles
    monkeypatch.delenv("CC_CLIENTS_FILE", raising=False)
    client_profiles.reset()
    try:
        a = client_profiles.load_text('{"clients":{"codex":{"protection":{"content_storage":"off"}}}}')
        assert a["ok"], a
        monkeypatch.setattr(client_profiles, "reload_if_changed", lambda: False)
        c, _ = _client(monkeypatch, FakeDB())
        j = c.get(URL).json()
        cs = j["clients"]["codex"]["content_storage"]
        assert (cs["effective"], cs["source"]) == ("off", "client_profile")
        assert j["fields"]["content_storage"]["effective"] == "on"  # the workspace's own view is unchanged
        assert "claude_code" not in j["clients"]
    finally:
        client_profiles.reset()
