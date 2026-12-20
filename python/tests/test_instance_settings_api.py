"""Admin-editable instance settings: GET/PUT/DELETE /api/settings/instance[/{name}], env lock, audit first, live debug."""
import datetime as dt

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import instance_settings as IS  # noqa: E402

NAMES = ("CC_PROXY_DEBUG", "CC_ANOMALY", "CC_TOKEN_EXPIRY_HOURS", "CC_DASHBOARD_CORS_ORIGINS", "CC_EVAL_JUDGING_CEILING",
         "CC_CLARITY_JUDGE_URL", "CC_CLARITY_JUDGE_MODEL", "CC_CLARITY_JUDGE_TIMEOUT_S", "CC_LOCAL_WORKSPACES",
         "CC_LOCAL_TOKEN_ENFORCEMENT",
         "CC_ANOMALY_INTERVAL_S", "CC_ANOMALY_WEBHOOK_URL", "CC_ANOMALY_WEBHOOK_KIND", "CC_INCIDENT_ESCALATE_H",
         "CC_WIDGET_DASHBOARDS", "CC_JUDGES_RULES", "CC_JUDGES_KILL", "CC_JUDGES_WORKSPACE_CAP_CENTS", "CC_RECONCILE_OK_PCT", "CC_RECONCILE_REVIEW_PCT", "CC_SHADOW_RUNS", "CC_SHADOW_CONSENT", "CC_SHADOW_KILL",
         "CC_SHADOW_SAMPLE_PCT", "CC_SHADOW_CAP_CENTS", "CC_MODERN_UI", "CC_ROLE_VIEWS", "CC_CONNECTORS", "CC_ENFORCEMENT_COVERAGE", "CC_RULE_STATS", "CC_EXTENSIONS", "CC_EXTENSIONS_REMOTE", "CC_COMPLIANCE_FRAMEWORKS", "CC_EXT_TRUST_BUNDLED_SEED", "CC_DEPLOYMENT_MODE", "CC_PROMPT_SECRET_SCAN_OVERRIDE")


TEST_KEY = "ab" * 32


class _Cur:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _Conn:
    """Just enough of a connection for the three statements instance_settings.py runs."""

    def __init__(self, store):
        self.s = store

    def execute(self, sql, params=()):
        head = " ".join(sql.split()).upper()
        if head.startswith("SELECT"):
            return _Cur([(n, v, at, by) for n, (v, at, by) in self.s.items()])
        if head.startswith("INSERT"):
            n, v, by = params
            self.s[n] = (v, dt.datetime(2026, 11, 18, tzinfo=dt.timezone.utc), by)
        elif head.startswith("DELETE"):
            self.s.pop(params[0], None)
        return _Cur([])

    def commit(self):
        pass


class FakeDB:
    read_only = False

    def __init__(self):
        self.store = {}
        self.audit = []
        self.audit_fails = False

    def reap_stale_spans(self, *a, **k):
        return 0

    def alert_job_connection(self):  # create_app registers the scheduled alert evaluator with this; never run here
        raise RuntimeError("not used by these tests")

    def log_audit(self, **kw):
        if self.audit_fails:
            raise RuntimeError("down")
        self.audit.append(kw)

    def instance_settings_load(self):
        return IS.load_all(_Conn(self.store))

    def instance_settings_view(self, env, started):
        return IS.view(_Conn(self.store), env, started)

    def instance_setting_save(self, name, value, actor):
        r = IS.save(_Conn(self.store), name, value, actor)
        IS.refresh(_Conn(self.store))
        return r

    def instance_setting_clear(self, name, actor):
        r = IS.clear(_Conn(self.store), name, actor)
        IS.refresh(_Conn(self.store))
        return r


@pytest.fixture
def env(monkeypatch):
    for n in NAMES:
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setenv("CC_ENCRYPTION_KEY", TEST_KEY)  # secret settings are stored encrypted with the installation key
    yield monkeypatch
    IS.set_snapshot({})


def _client(monkeypatch, db=None, role="admin"):
    import os
    import secrets
    from pathlib import Path

    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import Role, UserStore, create_token
    user = "test"
    if role != "admin":  # the token alone is not enough: the user must exist with that role
        user = f"{role}-is"
        store = UserStore(Path(os.environ["CC_DASHBOARD_USERS_PATH"]))
        if store.get_user(user) is None:
            store.create_user(user, secrets.token_urlsafe(18), role)
    db = db or FakeDB()
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token(user, role)
    c.db = db
    return c


def _changes(c):
    """The audit rows the route itself wrote (the access middleware also logs every write request)."""
    return [a for a in c.db.audit if a["action"] == "instance_setting_change"]


def _item(c, name):
    return {i["name"]: i for i in c.get("/api/settings/instance").json()["items"]}[name]


def test_get_lists_the_editable_settings_with_defaults(env):
    c = _client(env)
    r = c.get("/api/settings/instance")
    assert r.status_code == 200
    items = {i["name"]: i for i in r.json()["items"]}
    assert set(items) == set(NAMES)
    d = items["CC_TOKEN_EXPIRY_HOURS"]
    assert (d["value"], d["source"], d["locked"], d["editable"], d["applies"]) == ("24", "default", False, True, "restart")
    assert (d["min"], d["max"], d["pending_restart"]) == (1, 720, False)


def test_put_then_get_shows_ui_source_and_audits(env):
    c = _client(env)
    r = c.put("/api/settings/instance/CC_TOKEN_EXPIRY_HOURS", json={"value": "48"})
    assert r.status_code == 200, r.text
    i = _item(c, "CC_TOKEN_EXPIRY_HOURS")
    assert (i["value"], i["source"], i["locked"], i["pending_restart"], i["updated_by"]) == ("48", "ui", False, True, "test")
    assert len(_changes(c)) == 1
    assert _changes(c)[0]["resource_id"] == "CC_TOKEN_EXPIRY_HOURS" and '"48"' in _changes(c)[0]["detail"]


def test_env_locked_returns_409(env):
    env.setenv("CC_TOKEN_EXPIRY_HOURS", "12")
    c = _client(env)
    assert _item(c, "CC_TOKEN_EXPIRY_HOURS")["locked"] is True
    r = c.put("/api/settings/instance/CC_TOKEN_EXPIRY_HOURS", json={"value": "48"})
    assert r.status_code == 409 and c.db.store == {} and _changes(c) == []
    i = _item(c, "CC_TOKEN_EXPIRY_HOURS")
    assert (i["value"], i["source"]) == ("12", "env var")


def test_env_wins_over_a_stored_value(env):
    c = _client(env)
    c.put("/api/settings/instance/CC_TOKEN_EXPIRY_HOURS", json={"value": "48"})
    env.setenv("CC_TOKEN_EXPIRY_HOURS", "12")
    i = _item(c, "CC_TOKEN_EXPIRY_HOURS")
    assert (i["value"], i["source"], i["locked"]) == ("12", "env var", True)


@pytest.mark.parametrize("name", ["CC_NOPE", "CC_SECRET_KEY", "CC_ADMIN_PASSWORD", "CC_DASHBOARD_READ_ONLY",
                                  "CC_DASHBOARD_HOST", "CC_METRICS_DSN", "CC_PROXY_URL"])
def test_unknown_and_secret_names_422(env, name):
    c = _client(env)
    r = c.put(f"/api/settings/instance/{name}", json={"value": "x"})
    assert r.status_code == 422 and c.db.store == {} and _changes(c) == []


@pytest.mark.parametrize("name,value", [
    ("CC_TOKEN_EXPIRY_HOURS", "0"), ("CC_TOKEN_EXPIRY_HOURS", "721"), ("CC_TOKEN_EXPIRY_HOURS", "abc"),
    ("CC_TOKEN_EXPIRY_HOURS", "1.5"), ("CC_TOKEN_EXPIRY_HOURS", 1.5), ("CC_TOKEN_EXPIRY_HOURS", None),
    ("CC_ANOMALY", "maybe"),
    ("CC_DASHBOARD_CORS_ORIGINS", "*"), ("CC_DASHBOARD_CORS_ORIGINS", "example.com"),
    ("CC_DASHBOARD_CORS_ORIGINS", ",".join(f"https://a{i}.example" for i in range(21)))])
def test_bad_values_422(env, name, value):
    c = _client(env)
    r = c.put(f"/api/settings/instance/{name}", json={"value": value})
    assert r.status_code == 422 and r.json().get("reason") and c.db.store == {} and _changes(c) == []


def test_oversized_or_non_object_body_is_refused(env):
    c = _client(env)
    assert c.put("/api/settings/instance/CC_ANOMALY", json={"value": "x" * 3000}).status_code == 400
    assert c.put("/api/settings/instance/CC_ANOMALY", json=["on"]).status_code == 400


def test_origins_are_canonicalised(env):
    c = _client(env)
    c.put("/api/settings/instance/CC_DASHBOARD_CORS_ORIGINS", json={"value": "https://a.example, http://localhost:5173"})
    assert _item(c, "CC_DASHBOARD_CORS_ORIGINS")["value"] == "https://a.example,http://localhost:5173"


def test_delete_unset_is_ok_and_audited(env):
    c = _client(env)
    r = c.delete("/api/settings/instance/CC_ANOMALY")
    assert r.status_code == 200
    assert len(_changes(c)) == 1


def test_delete_returns_to_the_default(env):
    c = _client(env)
    c.put("/api/settings/instance/CC_TOKEN_EXPIRY_HOURS", json={"value": "48"})
    r = c.delete("/api/settings/instance/CC_TOKEN_EXPIRY_HOURS")
    assert r.status_code == 200
    i = _item(c, "CC_TOKEN_EXPIRY_HOURS")
    assert (i["value"], i["source"], i["pending_restart"]) == ("24", "default", False)
    assert c.delete("/api/settings/instance/CC_SECRET_KEY").status_code == 422


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_non_admin_403(env, role):
    c = _client(env, role=role)
    assert c.put("/api/settings/instance/CC_ANOMALY", json={"value": "on"}).status_code == 403
    assert c.delete("/api/settings/instance/CC_ANOMALY").status_code == 403
    assert c.get("/api/settings/instance").status_code == 403
    assert c.db.store == {}


def test_audit_failure_blocks_change(env):
    db = FakeDB()
    db.audit_fails = True
    c = _client(env, db)
    assert c.put("/api/settings/instance/CC_ANOMALY", json={"value": "on"}).status_code == 503
    assert c.delete("/api/settings/instance/CC_ANOMALY").status_code == 503
    assert db.store == {}


def test_read_only_dashboard_503_but_get_works(env):
    db = FakeDB()
    db.read_only = True
    c = _client(env, db)
    assert c.get("/api/settings/instance").status_code == 200
    r = c.put("/api/settings/instance/CC_ANOMALY", json={"value": "on"})
    assert r.status_code == 503 and r.json().get("error")
    assert c.delete("/api/settings/instance/CC_ANOMALY").status_code == 503


def test_no_database_get_works_from_defaults_put_503(env):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    env.setattr(server, "_get_db", lambda dsn: None)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    r = c.get("/api/settings/instance")
    assert r.status_code == 200 and {i["name"] for i in r.json()["items"]} == set(NAMES)
    assert c.put("/api/settings/instance/CC_ANOMALY", json={"value": "on"}).status_code == 503


def test_live_flag_takes_effect(env):
    from context_compiler import anomaly_tick
    c = _client(env)
    assert anomaly_tick.enabled() is False
    assert c.put("/api/settings/instance/CC_ANOMALY", json={"value": "on"}).status_code == 200
    assert anomaly_tick.enabled() is True
    assert _item(c, "CC_ANOMALY")["pending_restart"] is False
    c.delete("/api/settings/instance/CC_ANOMALY")
    assert anomaly_tick.enabled() is False


def test_debug_mode_is_changed_only_on_the_debug_setup_page(env):
    """Debug mode holds live requests: the generic editor refuses it (409), whatever the value, and says where it is changed."""
    c = _client(env)
    i = _item(c, "CC_PROXY_DEBUG")
    assert i["label"] == "Debug mode (holds live requests)" and i["editable"] is False and i["managed_at"] == "/debug/setup"
    for r in (c.put("/api/settings/instance/CC_PROXY_DEBUG", json={"value": "on"}), c.delete("/api/settings/instance/CC_PROXY_DEBUG")):
        assert r.status_code == 409 and r.json()["reason"] == "managed_elsewhere"
    assert c.db.store == {} and _changes(c) == []


def test_env_one_still_turns_debug_on(env):
    from context_compiler.dashboard import server
    _client(env)
    env.setenv("CC_PROXY_DEBUG", "1")
    assert server._env_debug_on() is True


def test_stored_values_apply_at_startup(env):
    from context_compiler.dashboard import auth
    db = FakeDB()
    db.store.update({"CC_TOKEN_EXPIRY_HOURS": ("72", None, "x"), "CC_DASHBOARD_CORS_ORIGINS": ("https://a.example", None, "x")})
    env.setattr(auth, "TOKEN_EXPIRY_HOURS", 24)
    c = _client(env, db)
    assert auth.TOKEN_EXPIRY_HOURS == 72
    assert _item(c, "CC_TOKEN_EXPIRY_HOURS")["pending_restart"] is False


def test_anomaly_enabled_follows_effective_value(env):
    from context_compiler import anomaly_tick
    IS.set_snapshot({"CC_ANOMALY": "on"})
    assert anomaly_tick.enabled(IS.overlay_env({})) is True
    assert anomaly_tick.enabled(IS.overlay_env({"CC_ANOMALY": "off"})) is False


def test_unset_defaults_match_the_consumers(env):
    from context_compiler import anomaly_tick
    IS.set_snapshot({})
    assert IS.effective("CC_PROXY_DEBUG") == "off" and IS.flag_on("CC_PROXY_DEBUG") is False
    assert anomaly_tick.enabled({}) is False and IS.effective("CC_ANOMALY") == "off"
    assert IS.effective("CC_TOKEN_EXPIRY_HOURS") == "24" and IS.effective("CC_DASHBOARD_CORS_ORIGINS") == ""


def test_overview_marks_editable_items(env):
    from context_compiler.config_overview import overview
    by = {i["name"]: i for i in overview({"CC_SECRET_KEY": "s"}, None, False, "local")["items"]}
    for n in NAMES:
        assert by[n]["editable"] is True
    for n in ("CC_SECRET_KEY", "CC_DASHBOARD_READ_ONLY", "CC_DASHBOARD_HOST", "CC_METRICS_DSN", "ui:Budgets"):
        assert by[n]["editable"] is False


def test_route_permissions_and_scope():
    from context_compiler.dashboard import access, scope
    for k in (("GET", "/api/settings/instance"), ("PUT", "/api/settings/instance/{name}"),
              ("DELETE", "/api/settings/instance/{name}")):
        assert access.ROUTE_PERMISSIONS[k] == "config" and scope.ROUTE_SCOPES[k] == scope.INSTALL


def test_table_is_platform_classified():
    from context_compiler import rls
    assert rls.TENANCY["cc_instance_settings"] == "platform"
    assert "_DashboardDB.instance_settings_connection" in rls.SYSTEM_CONNECTION_CALLERS


HOOK = "https://hooks.slack.com/services/T000/B000/SECRETSECRET"


def test_secret_setting_is_stored_encrypted_and_read_back(env):
    c = _client(env)
    assert c.put("/api/settings/instance/CC_ANOMALY_WEBHOOK_URL", json={"value": HOOK}).status_code == 200
    raw = c.db.store["CC_ANOMALY_WEBHOOK_URL"][0]
    assert raw.startswith("ccenc1:") and "SECRET" not in raw and "hooks.slack.com" not in raw
    assert IS.effective("CC_ANOMALY_WEBHOOK_URL") == HOOK  # decrypted in the Rust core on read
    assert _item(c, "CC_ANOMALY_WEBHOOK_URL")["value"] == "https://hooks.slack.com/..."
    assert _item(c, "CC_ANOMALY_WEBHOOK_URL")["secret"] is True and _item(c, "CC_ANOMALY")["secret"] is False
    c.put("/api/settings/instance/CC_ANOMALY", json={"value": "on"})
    assert c.db.store["CC_ANOMALY"][0] == "on"  # non-secret values stay as they are


def test_legacy_plaintext_secret_reads_and_is_encrypted_on_next_write(env):
    c = _client(env)
    c.db.store["CC_ANOMALY_WEBHOOK_URL"] = (HOOK, dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc), "old")
    IS.refresh(_Conn(c.db.store))
    assert IS.effective("CC_ANOMALY_WEBHOOK_URL") == HOOK
    assert _item(c, "CC_ANOMALY_WEBHOOK_URL")["has_value"] is True
    assert c.put("/api/settings/instance/CC_ANOMALY_WEBHOOK_URL", json={"value": HOOK}).status_code == 200
    assert c.db.store["CC_ANOMALY_WEBHOOK_URL"][0].startswith("ccenc1:")


def test_secret_without_the_installation_key_is_refused_and_not_stored(env):
    env.delenv("CC_ENCRYPTION_KEY")
    c = _client(env)
    r = c.put("/api/settings/instance/CC_ANOMALY_WEBHOOK_URL", json={"value": HOOK})
    assert r.status_code == 409 and r.json()["reason"] == "encryption_key_missing"
    assert c.db.store == {} and _changes(c) == [] and "SECRET" not in r.text


def test_encrypted_secret_with_the_wrong_or_missing_key_reads_as_unset(env):
    c = _client(env)
    c.put("/api/settings/instance/CC_ANOMALY_WEBHOOK_URL", json={"value": HOOK})
    env.setenv("CC_ENCRYPTION_KEY", "cd" * 32)
    IS.refresh(_Conn(c.db.store))
    assert IS.effective("CC_ANOMALY_WEBHOOK_URL") == ""
    env.delenv("CC_ENCRYPTION_KEY")
    assert _item(c, "CC_ANOMALY_WEBHOOK_URL")["has_value"] is False


def test_presets_route_lists_the_rust_presets_with_what_each_would_change(env):
    env.setenv("CC_DASHBOARD_PUBLIC_URL", "https://aq.example.com")
    c = _client(env)
    body = c.get("/api/settings/presets").json()
    ids = [p["id"] for p in body["presets"]]
    assert ids == ["solo", "team", "org", "regulated"]
    team = next(p for p in body["presets"] if p["id"] == "team")
    assert team["refusal"] is None and team["mode"] == "hybrid" and team["aliases"] == ["single-team"]
    assert {"name": "CC_DEPLOYMENT_MODE", "from": "proxy", "to": "hybrid"} in team["changes"]
    solo = next(p for p in body["presets"] if p["id"] == "solo")
    assert not [x for x in solo["changes"] if x["name"] == "CC_DEPLOYMENT_MODE"]  # proxy is already the mode


def test_presets_route_says_why_a_shared_preset_cannot_run_on_a_loopback_install(env):
    env.delenv("CC_DASHBOARD_PUBLIC_URL", raising=False)
    c = _client(env)
    by_id = {p["id"]: p for p in c.get("/api/settings/presets").json()["presets"]}
    assert by_id["solo"]["refusal"] is None
    for pid in ("team", "org", "regulated"):
        assert "loopback" in by_id[pid]["refusal"]
