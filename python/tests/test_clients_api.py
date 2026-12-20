"""Clients & routing editor, Phase A (docs/handoff/clients-editor): the managed clients file and its routes on the real
dashboard app (real guard, real Rust validator and matcher), with the managed file in a temp dir (never the real
~/.context-compiler). Every secret-looking value below is made up."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
from context_compiler import client_profiles  # noqa: E402
from context_compiler.dashboard import clients_api, routing_api, server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402

FAKE_SECRET = "sk-ant-" + "y" * 30  # made up; must never come back or reach the audit


class _Db:
    read_only = False

    def __init__(self, fail_audit=False):
        self.rows, self.fail_audit = [], fail_audit

    def reap_stale_spans(self, *a, **k):
        return 0

    def log_audit(self, **kw):
        if self.fail_audit and str(kw.get("action", "")).startswith("clients_"):
            raise RuntimeError("down")
        self.rows.append(kw)


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.delenv("CC_CLIENTS_FILE", raising=False)
    monkeypatch.delenv("CC_CLIENTS_MANAGED_FILE", raising=False)
    monkeypatch.setattr(client_profiles, "_state_dir", lambda: tmp_path)
    client_profiles.reset()
    routing_api.clear_cache()
    clients_api.reset_limits()
    yield tmp_path
    client_profiles.reset()
    routing_api.clear_cache()
    clients_api.reset_limits()


def _app(monkeypatch, db=None):
    db = db or _Db()
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    monkeypatch.setenv("CC_PROXY_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(routing_api, "read_status", lambda env: None)
    return server.create_app(""), db


def _h(app, role=Role.ADMIN):
    return auth(make_user(app, role).token)


def _ver(p: Path):
    return "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest()


TABLE = {"clients": {"aider": {"match": {"routes": ["/v1/messages"], "user_agent": ["aider"]}, "level": "O1"}}}


def test_routes_declared_with_permissions_and_org_scope():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES
    want = {("GET", "/api/connect/clients/config"): "read", ("POST", "/api/connect/clients/validate"): "read",
            ("POST", "/api/connect/clients/match"): "read", ("PUT", "/api/connect/clients/config"): "config",
            ("GET", "/api/connect/clients/versions"): "read", ("POST", "/api/connect/clients/revert"): "config"}
    assert set(clients_api.ROUTES) == set(want)
    for k, perm in want.items():
        assert ROUTE_PERMISSIONS[k] == perm
        assert ROUTE_SCOPES[k] == "install"


# ── the managed path the proxy and the dashboard share ──

def test_managed_path_absent_means_builtins_exactly_as_today(state):
    assert client_profiles.clients_path() is None
    assert client_profiles.effective()["digest"] == client_profiles.builtin_digest()
    assert client_profiles.reload_if_changed() is False


def test_managed_file_is_read_when_env_unset_and_hot_reloaded(state):
    t = [0.0]
    client_profiles._clock = lambda: t[0]
    try:
        (state / "clients.json").write_text(json.dumps(TABLE), encoding="utf-8")
        assert client_profiles.clients_path() == str(state / "clients.json")
        assert "aider" in client_profiles.effective()["clients"]
        TABLE2 = {"clients": {"aider": {"level": "O2"}}}
        p = state / "clients.json"
        p.write_text(json.dumps(TABLE2), encoding="utf-8")
        os.utime(p, ns=(p.stat().st_atime_ns, p.stat().st_mtime_ns + 5_000_000_000))
        t[0] += 2.0
        assert client_profiles.reload_if_changed() is True
        assert client_profiles.effective()["clients"]["aider"]["level"] == "O2"
    finally:
        import time
        client_profiles._clock = time.monotonic


def test_managed_file_created_after_start_is_picked_up(state):
    t = [0.0]
    client_profiles._clock = lambda: t[0]
    try:
        assert client_profiles.effective()["digest"] == client_profiles.builtin_digest()
        (state / "clients.json").write_text(json.dumps(TABLE), encoding="utf-8")
        t[0] += 2.0
        assert client_profiles.reload_if_changed() is True
        assert "aider" in client_profiles.effective()["clients"]
    finally:
        import time
        client_profiles._clock = time.monotonic


def test_env_file_wins_over_managed_file(state, monkeypatch, tmp_path_factory):
    other = tmp_path_factory.mktemp("env") / "c.json"
    other.write_text(json.dumps({"clients": {"zed": {"match": {"routes": ["/v1/messages"], "user_agent": ["zed"]}}}}))
    (state / "clients.json").write_text(json.dumps(TABLE), encoding="utf-8")
    monkeypatch.setenv("CC_CLIENTS_FILE", str(other))
    client_profiles.reset()
    assert client_profiles.clients_path() == str(other)
    assert "zed" in client_profiles.effective()["clients"] and "aider" not in client_profiles.effective()["clients"]


# ── routes ──

def test_get_config_without_file(state, monkeypatch):
    app, _ = _app(monkeypatch)
    d = local_client(app).get("/api/connect/clients/config", headers=_h(app, Role.VIEWER)).json()
    assert d["exists"] is False and d["version"] is None and d["file_name"] == "clients.json"
    assert d["content"] == {} and d["env_file_in_use"] is False
    assert {"claude_code", "codex"} <= set(d["effective"]["clients"]) and d["built_in"] == ["claude_code", "codex", "embedded_sdk"]
    assert str(state) not in json.dumps(d)  # base name only


def test_get_config_carries_the_validators_option_lists_and_upstream_choices(state, monkeypatch):
    # enumerated inputs (plan 2026-11-12): the editor copies no list; they come from cc-policy clients::field_options
    app, _ = _app(monkeypatch)
    d = local_client(app).get("/api/connect/clients/config", headers=_h(app, Role.VIEWER)).json()
    o = d["options"]
    assert o["level"] == ["O0", "O1", "O2", "O3"] and o["max_depth"] == [0, 1, 2, 3]
    assert o["tools_mode"] == ["gate", "deny_all"] and o["agents_reach"] == ["none", "listed", "all"]
    assert o["protection"]["workflow_capture"] == ["off", "metadata", "content"]
    assert o["protection"]["privacy_mode"] == ["standard", "encrypted", "sealed"]
    assert o["auth"] == ["passthrough", "proxy_key"] and o["auth_ref_prefix"] == "ref:"
    assert o["routes"] == ["/v1/messages", "/v1/responses"]
    assert d["upstreams"] == []  # no upstreams table: Inherit only


def test_save_writes_atomically_backs_up_audits_and_reloads(state, monkeypatch):
    app, db = _app(monkeypatch)
    c, h = local_client(app), _h(app)
    r = c.put("/api/connect/clients/config", headers=h, json={"table": TABLE, "expected_version": None})
    assert r.status_code == 200, r.text
    p = state / "clients.json"
    assert json.loads(p.read_text()) == TABLE and r.json()["version"] == _ver(p)
    assert "aider" in client_profiles.effective()["clients"]
    row = [x for x in db.rows if x["action"] == "clients_save"][-1]
    assert "aider" in row["detail"] and "O1" not in row["detail"]
    assert not list(state.glob("clients.json.bak.*"))  # nothing to back up the first time
    assert not [f for f in state.iterdir() if f.name.startswith(".clients") or f.suffix == ".tmp"]
    v1 = r.json()["version"]
    t2 = {"clients": {"aider": {"match": {"routes": ["/v1/messages"], "user_agent": ["aider"]}, "level": "O3"}}}
    r2 = c.put("/api/connect/clients/config", headers=h, json={"table": t2, "expected_version": v1})
    assert r2.status_code == 200
    baks = list(state.glob("clients.json.bak.*"))
    assert len(baks) == 1 and json.loads(baks[0].read_text()) == TABLE
    vs = c.get("/api/connect/clients/versions", headers=h).json()["versions"]
    assert [v["name"] for v in vs] == [baks[0].name] and vs[0]["version"] == _ver(baks[0])


def test_stale_version_refused_and_file_unchanged(state, monkeypatch):
    app, _ = _app(monkeypatch)
    c, h = local_client(app), _h(app)
    (state / "clients.json").write_text(json.dumps(TABLE))
    before = (state / "clients.json").read_bytes()
    r = c.put("/api/connect/clients/config", headers=h, json={"table": {}, "expected_version": "sha256:" + "0" * 64})
    assert r.status_code == 409 and r.json()["error"] == "stale"
    r = c.put("/api/connect/clients/config", headers=h, json={"table": {}, "expected_version": None})
    assert r.status_code == 409
    assert (state / "clients.json").read_bytes() == before


def test_validation_refusal_returns_codes_only(state, monkeypatch):
    app, db = _app(monkeypatch)
    c, h = local_client(app), _h(app)
    bad = {"clients": {"aider": {"level": "O9", "auth": FAKE_SECRET, "api_key": "x"}}}
    v = c.post("/api/connect/clients/validate", headers=_h(app, Role.VIEWER), json={"table": bad})
    assert v.status_code == 200
    codes = {i["code"] for i in v.json()["issues"]}
    assert v.json()["ok"] is False and {"bad_level", "secret_in_profile"} <= codes
    r = c.put("/api/connect/clients/config", headers=h, json={"table": bad, "expected_version": None})
    assert r.status_code == 422 and r.json()["error"] == "invalid"
    assert FAKE_SECRET not in r.text and FAKE_SECRET not in v.text
    assert not (state / "clients.json").exists()
    assert all(FAKE_SECRET not in json.dumps(x) for x in db.rows)
    ok = c.post("/api/connect/clients/validate", headers=h, json={"table": TABLE}).json()
    assert ok["ok"] is True and ok["issues"] == [] and ok["added"] == ["aider"]


def test_unknown_body_fields_and_size_cap(state, monkeypatch):
    app, _ = _app(monkeypatch)
    c, h = local_client(app), _h(app)
    assert c.put("/api/connect/clients/config", headers=h,
                 json={"table": {}, "expected_version": None, "path": "x"}).status_code == 400
    big = {"table": {"clients": {}}, "expected_version": None, "pad": "a" * (clients_api.MAX_BODY + 10)}
    assert c.put("/api/connect/clients/config", headers=h, json=big).status_code == 413
    assert c.post("/api/connect/clients/validate", headers=h, json=big).status_code == 413
    assert c.post("/api/connect/clients/validate", headers=h, json={"table": []}).status_code == 400
    assert not (state / "clients.json").exists()


def test_audit_failure_is_503_and_nothing_changes(state, monkeypatch):
    app, _ = _app(monkeypatch, _Db(fail_audit=True))
    c, h = local_client(app), _h(app)
    (state / "clients.json").write_text(json.dumps(TABLE))
    before, v = (state / "clients.json").read_bytes(), _ver(state / "clients.json")
    r = c.put("/api/connect/clients/config", headers=h, json={"table": {}, "expected_version": v})
    assert r.status_code == 503
    assert (state / "clients.json").read_bytes() == before and not list(state.glob("clients.json.bak.*"))


def test_viewer_and_operator_cannot_write(state, monkeypatch):
    app, _ = _app(monkeypatch)
    c = local_client(app)
    for role in (Role.VIEWER, Role.OPERATOR):
        h = _h(app, role)
        assert c.put("/api/connect/clients/config", headers=h,
                     json={"table": TABLE, "expected_version": None}).status_code == 403
        assert c.post("/api/connect/clients/revert", headers=h, json={"name": "x"}).status_code == 403
    assert not (state / "clients.json").exists()


def test_env_file_in_use_refuses_writes(state, monkeypatch, tmp_path_factory):
    other = tmp_path_factory.mktemp("env") / "c.yaml"
    other.write_text("{}")
    monkeypatch.setenv("CC_CLIENTS_FILE", str(other))
    app, _ = _app(monkeypatch)
    c, h = local_client(app), _h(app)
    d = c.get("/api/connect/clients/config", headers=h).json()
    assert d["env_file_in_use"] is True and d["file_name"] == "c.yaml"
    r = c.put("/api/connect/clients/config", headers=h, json={"table": TABLE, "expected_version": d["version"]})
    assert r.status_code == 409 and r.json()["error"] == "env_file_in_use"
    assert other.read_text() == "{}"


def test_backups_keep_last_ten_and_revert(state, monkeypatch):
    app, db = _app(monkeypatch)
    c, h = local_client(app), _h(app)
    ver = None
    for i in range(13):
        t = {"clients": {"aider": {"match": {"routes": ["/v1/messages"], "user_agent": ["aider"]},
                                   "level": f"O{i % 4}"}}}
        r = c.put("/api/connect/clients/config", headers=h, json={"table": t, "expected_version": ver})
        assert r.status_code == 200, r.text
        ver = r.json()["version"]
    baks = sorted(state.glob("clients.json.bak.*"))
    assert len(baks) == clients_api.KEEP_BACKUPS == 10
    oldest_kept = baks[0]
    want = oldest_kept.read_bytes()
    r = c.post("/api/connect/clients/revert", headers=h, json={"name": oldest_kept.name, "expected_version": ver})
    assert r.status_code == 200, r.text
    assert (state / "clients.json").read_bytes() == want
    assert len(list(state.glob("clients.json.bak.*"))) == 10
    assert any(x["action"] == "clients_revert" for x in db.rows)


def test_revert_refuses_paths_and_bad_names(state, monkeypatch):
    app, _ = _app(monkeypatch)
    c, h = local_client(app), _h(app)
    (state.parent / "evil.json").write_text(json.dumps(TABLE))
    for name in ("..\\evil.json", "../evil.json", str(state.parent / "evil.json"), "C:\\x\\clients.json.bak.20260101T000000000000Z",
                 "clients.json.bak.20260101T000000000000Z/../../evil.json", "clients.json", ""):
        r = c.post("/api/connect/clients/revert", headers=h, json={"name": name, "expected_version": None})
        assert r.status_code in (400, 404), name
    assert not (state / "clients.json").exists()
    assert c.post("/api/connect/clients/revert", headers=h,
                  json={"name": "clients.json.bak.20260101T000000000000Z", "expected_version": None}).status_code == 404


def test_revert_of_invalid_backup_is_refused(state, monkeypatch):
    app, _ = _app(monkeypatch)
    c, h = local_client(app), _h(app)
    (state / "clients.json.bak.20260101T000000000000Z").write_text(json.dumps({"clients": {"a": {"level": "O9"}}}))
    r = c.post("/api/connect/clients/revert", headers=h,
               json={"name": "clients.json.bak.20260101T000000000000Z", "expected_version": None})
    assert r.status_code == 422
    assert not (state / "clients.json").exists()


def test_writes_are_rate_limited(state, monkeypatch):
    app, _ = _app(monkeypatch)
    c, h = local_client(app), _h(app)
    codes = [c.put("/api/connect/clients/config", headers=h, json={"table": {"clients": {"aider": {"level": "O9"}}},
                                                                    "expected_version": None}).status_code
             for _ in range(clients_api.WRITES_PER_MIN + 1)]
    assert codes[-1] == 429 and 429 not in codes[:-1]


def test_match_uses_the_rust_resolver(state, monkeypatch):
    app, _ = _app(monkeypatch)
    c, h = local_client(app), _h(app, Role.VIEWER)
    r = c.post("/api/connect/clients/match", headers=h, json={"route": "/v1/messages?beta=true", "user_agent": "claude-cli/2.1"})
    d = r.json()
    assert d["client"] == "claude_code" and d["matched_by"] == "user_agent" and d["profile"]["level"] == "O2"
    assert d["applies"] is True and d["route"] == "/v1/messages"
    d = c.post("/api/connect/clients/match", headers=h, json={"route": "/v1/responses", "user_agent": "codex_cli_rs/0.1"}).json()
    assert d["client"] == "codex"
    d = c.post("/api/connect/clients/match", headers=h, json={"route": "/v1/chat/completions", "user_agent": "codex"}).json()
    assert d["applies"] is False and d["client"] is None
    d = c.post("/api/connect/clients/match", headers=h, json={"route": "/v1/messages", "user_agent": "curl/8"}).json()
    assert d["matched_by"] == "default" and d["client"] == "default"
    assert c.post("/api/connect/clients/match", headers=h, json={"route": 3}).status_code == 400


def test_get_config_hides_content_of_a_refused_hand_edited_file(state, monkeypatch):
    (state / "clients.json").write_text(json.dumps({"clients": {"aider": {"auth": FAKE_SECRET}}}))
    app, _ = _app(monkeypatch)
    r = local_client(app).get("/api/connect/clients/config", headers=_h(app))
    d = r.json()
    assert d["exists"] is True and d["content"] is None and "secret_in_profile" in {i["code"] for i in d["file_issues"]}
    assert FAKE_SECRET not in r.text


def test_tests_never_see_the_real_managed_file():
    from _isolate import in_real_state
    assert os.environ.get("CC_CLIENTS_MANAGED_FILE") and not in_real_state(os.environ["CC_CLIENTS_MANAGED_FILE"])


def test_two_saves_with_one_version_only_one_wins(state, monkeypatch):
    import threading
    app, _ = _app(monkeypatch)
    h = _h(app)
    codes = []

    def put(level):
        c = local_client(app)
        t = {"clients": {"aider": {"match": {"routes": ["/v1/messages"], "user_agent": ["aider"]}, "level": level}}}
        codes.append(c.put("/api/connect/clients/config", headers=h, json={"table": t, "expected_version": None}).status_code)
    ts = [threading.Thread(target=put, args=(lv,)) for lv in ("O1", "O2")]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(codes) == [200, 409]


def test_backup_name_ascii_only_and_no_trailing_newline(state, monkeypatch):
    app, _ = _app(monkeypatch)
    c, h = local_client(app), _h(app)
    for name in ("clients.json.bak.20260101T000000000000Z\n", "clients.json.bak.2026010\u0661T000000000000Z"):
        assert c.post("/api/connect/clients/revert", headers=h, json={"name": name, "expected_version": None}).status_code == 400


def test_refuses_to_write_through_a_link(state, monkeypatch, tmp_path_factory):
    target = tmp_path_factory.mktemp("t") / "real.json"
    target.write_text("{}")
    try:
        os.symlink(target, state / "clients.json")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    app, _ = _app(monkeypatch)
    r = local_client(app).put("/api/connect/clients/config", headers=_h(app),
                              json={"table": TABLE, "expected_version": _ver(target)})
    assert r.status_code == 409 and r.json()["error"] == "managed_file_is_link"
    assert target.read_text() == "{}"


def test_link_check_refuses_when_the_path_is_a_reparse_point(state, monkeypatch):
    app, _ = _app(monkeypatch)
    monkeypatch.setattr(clients_api, "_is_link", lambda p: True)
    r = local_client(app).put("/api/connect/clients/config", headers=_h(app), json={"table": TABLE, "expected_version": None})
    assert r.status_code == 409 and r.json()["error"] == "managed_file_is_link"
    assert not (state / "clients.json").exists()


# ---- client-profile protection (plan 2026-11-10) ----

PROT_TABLE = {"clients": {"codex": {"protection": {"content_storage": "off", "privacy_mode": "encrypted"}}}}


def test_protection_field_is_validated_saved_and_shown(state, monkeypatch):
    app, db = _app(monkeypatch)
    c, h = local_client(app), _h(app)
    ok = c.post("/api/connect/clients/validate", headers=h, json={"table": PROT_TABLE}).json()
    assert ok["ok"] is True and ok["overridden"] == ["codex"]
    r = c.put("/api/connect/clients/config", headers=h, json={"table": PROT_TABLE, "expected_version": None})
    assert r.status_code == 200, r.text
    g = c.get("/api/connect/clients/config", headers=h).json()
    assert g["content"]["clients"]["codex"]["protection"]["content_storage"] == "off"
    assert g["effective"]["clients"]["codex"]["protection_levels"]["privacy_mode"] == "encrypted"
    m = c.post("/api/connect/clients/match", headers=h, json={"route": "/v1/responses", "user_agent": "codex_cli_rs/0.1"}).json()
    assert m["client"] == "codex" and m["profile"]["protection"] == {
        "privacy_mode": "encrypted", "content_storage": "off", "debug_logs": None, "workflow_capture": None}
    assert m["profile"]["protection_levels"]["content_storage"] == "off"
    row = [x for x in db.rows if x["action"] == "clients_save"][-1]
    assert "codex" in row["detail"] and "encrypted" not in row["detail"]  # ids only in the audit


def test_protection_refusal_codes_only_and_nothing_written(state, monkeypatch):
    app, db = _app(monkeypatch)
    c, h = local_client(app), _h(app)
    for body, code in [({"privacy_mode": "strict"}, "bad_protection"), ({"debug_logs": True}, "bad_protection"),
                       ({"keep_days": 3}, "unknown_field"), ({"scan_off": True}, "control_disable_attempt")]:
        t = {"clients": {"codex": {"protection": body}}}
        r = c.put("/api/connect/clients/config", headers=h, json={"table": t, "expected_version": None})
        assert r.status_code == 422 and r.json()["error"] == "invalid", (body, r.text)
        assert code in {i["code"] for i in r.json()["issues"]}
        assert "strict" not in r.text
    assert not (state / "clients.json").exists()


def test_protection_section_in_the_routing_rows(state, monkeypatch):
    (state / "clients.json").write_text(json.dumps(PROT_TABLE))
    client_profiles.reload_now()
    routing_api.clear_cache()
    rows = routing_api.build({}, None)["clients"]
    codex = next(r for r in rows if r["id"] == "codex")
    assert codex["protection"]["content_storage"] == "off" and codex["protection_levels"]["content_storage"] == "off"
    claude = next(r for r in rows if r["id"] == "claude_code")
    assert claude["protection"] == {"privacy_mode": None, "content_storage": None, "debug_logs": None, "workflow_capture": None}
