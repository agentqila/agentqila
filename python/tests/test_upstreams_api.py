"""Clients & routing editor, Phase B (docs/handoff/upstreams-editor): the managed upstreams file, its routes on the real
dashboard app (real guard, real Rust validator) and the connectivity test's guard. The managed file lives in a temp
dir (never the real ~/.context-compiler). No test makes a network call: DNS, connect and TLS are fakes."""
from __future__ import annotations

import hashlib
import json
import socket
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
from context_compiler import upstream_routes  # noqa: E402
from context_compiler.dashboard import routing_api, server, upstreams_api  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, make_user  # noqa: E402

FAKE_SECRET = "sk-ant-" + "z" * 30  # made up

ROW = {"id": "anthropic", "base": "https://api.anthropic.com", "family": "anthropic", "default_for": ["anthropic"]}
TABLE = {"upstreams": [ROW, {"id": "openai", "base": "https://api.openai.com", "family": "openai_responses",
                             "default_for": ["openai_responses"], "key": {"env": "OPENAI_API_KEY"}}]}


class _Db:
    read_only = False

    def __init__(self, fail_audit=False):
        self.rows, self.fail_audit = [], fail_audit

    def reap_stale_spans(self, *a, **k):
        return 0

    def log_audit(self, **kw):
        if self.fail_audit and str(kw.get("action", "")).startswith("upstreams_"):
            raise RuntimeError("down")
        self.rows.append(kw)


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.delenv("CC_UPSTREAMS_FILE", raising=False)
    monkeypatch.delenv("CC_SANDBOX", raising=False)
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    monkeypatch.setenv("CC_UPSTREAMS_MANAGED_FILE", str(tmp_path / "upstreams.json"))
    upstreams_api.reset_limits()
    routing_api.clear_cache()
    yield tmp_path
    upstreams_api.reset_limits()


@pytest.fixture
def no_net(monkeypatch):
    """Every network primitive the test uses is a fake; a real one would fail the test."""
    def boom(*a, **k):
        raise AssertionError("real network call")
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket, "getaddrinfo", boom)
    calls = {"connect": [], "tls": []}
    return calls


def _app(monkeypatch, db=None, status=None):
    db = db or _Db()
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    monkeypatch.setenv("CC_PROXY_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(routing_api, "read_status", lambda env: status)
    return server.create_app(""), db


def _client(app, role=Role.ADMIN):
    from fastapi.testclient import TestClient
    c = TestClient(app)
    c.headers.update(auth(make_user(app, role).token))
    return c


def _ver(p: Path):
    return "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest()


def _actions(db):
    return [r["action"] for r in db.rows if str(r.get("action", "")).startswith("upstreams_")]


# ── declarations ──

def test_routes_declared_config_and_org_scope():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES
    for k in upstreams_api.ROUTES:
        assert ROUTE_PERMISSIONS[k] == "config"
        assert ROUTE_SCOPES[k] == "install"


# ── the proxy learns the default path; absent file: routed mode stays off ──

def test_proxy_path_absent_managed_file_means_single_upstream(state):
    assert upstream_routes.configured({}) is None
    assert upstream_routes.load({}, default_keys={}, base_timeouts=None) is None


def test_proxy_reads_managed_file_when_env_unset_and_env_wins(state, tmp_path):
    p = state / "upstreams.json"
    p.write_text(json.dumps(TABLE), encoding="utf-8")
    assert upstream_routes.configured({}) == str(p)
    other = tmp_path / "env.json"
    other.write_text(json.dumps(TABLE), encoding="utf-8")
    assert upstream_routes.configured({"CC_UPSTREAMS_FILE": str(other)}) == str(other)
    from context_compiler.upstream_deadline import Timeouts
    t = upstream_routes.load({}, default_keys={}, base_timeouts=Timeouts(connect=1, header=1, idle=1, overall=1))
    try:
        st = t.status()
        assert st["ok"] and st["version"] == _ver(p) and st["source"] == "managed"
    finally:
        from context_compiler import _core
        _core.upstreams_reset()


# ── reads and validation ──

def test_config_without_file_and_proxy_view(state, monkeypatch):
    app, _ = _app(monkeypatch, status={"upstreams": None})
    c = _client(app)
    r = c.get("/api/connect/upstreams/config").json()
    assert r["exists"] is False and r["version"] is None and r["content"] is None and r["env_file_in_use"] is False
    assert r["proxy"]["mode"] == "single"


def test_account_row_validation_save_and_status(state, monkeypatch):
    app, _ = _app(monkeypatch)
    c = _client(app)
    row = {"id": "chatgpt", "base": "https://chatgpt.com/backend-api/codex", "family": "openai_responses"}
    table = {"upstreams": [row]}
    valid = c.post("/api/connect/upstreams/validate", json={"table": table})
    assert valid.status_code == 200 and valid.json()["ok"]
    for extra in ({"key": {"env": "OPENAI_API_KEY"}}, {"refs": {"team": {"env": "TEAM_API_KEY"}}}):
        refused = c.post("/api/connect/upstreams/validate", json={"table": {"upstreams": [{**row, **extra}]}})
        assert not refused.json()["ok"]
        assert "key_not_allowed" in str(refused.json())
    prompted = c.post("/api/connect/upstreams/validate", json={"table": {"upstreams": [{**row, "prompt": "greeter@production"}]}})
    assert not prompted.json()["ok"] and "bad_prompt" in str(prompted.json()) and "greeter" not in str(prompted.json())
    saved = c.put("/api/connect/upstreams/config", json={"table": table, "expected_version": None})
    assert saved.status_code == 200, saved.text
    current = c.get("/api/connect/upstreams/config").json()
    assert current["content"] == table
    assert current["rows"][0]["account_backend"] is True
    o = current["options"]  # enumerated inputs (plan 2026-11-12): from cc-policy upstreams::field_options
    assert o["family"] == ["anthropic", "openai_responses", "openai_chat"] and o["timeouts"] == ["connect", "header", "idle", "overall"]
    assert o["wire"]["openai_chat"] == "openai" and o["key_env"]["anthropic"] == "ANTHROPIC_API_KEY"
    assert any(b["base"] == "https://api.anthropic.com" for b in o["bases"])
    from context_compiler.dashboard import upstreams_api
    assert upstreams_api.row_choices() == [{"id": "chatgpt", "family": "openai_responses", "enabled": True}]


def test_viewer_is_refused_every_route(state, monkeypatch):
    app, _ = _app(monkeypatch)
    c = _client(app, Role.VIEWER)
    assert c.get("/api/connect/upstreams/config").status_code == 403
    assert c.post("/api/connect/upstreams/test", json={"id": "anthropic"}).status_code == 403
    assert c.put("/api/connect/upstreams/config", json={"table": TABLE, "expected_version": None}).status_code == 403


def test_validate_returns_codes_never_values(state, monkeypatch):
    app, _ = _app(monkeypatch)
    c = _client(app)
    bad = {"upstreams": [{**ROW, "key": FAKE_SECRET}, {"id": "x", "base": "https://10.0.0.5", "family": "anthropic"},
                         {"id": "y", "base": "https://169.254.169.254", "family": "anthropic"},
                         {"id": "z", "base": "http://api.anthropic.com", "family": "anthropic"}]}
    r = c.post("/api/connect/upstreams/validate", json={"table": bad})
    assert r.status_code == 200
    codes = {(i["code"], i["index"]) for i in r.json()["issues"]}
    assert ("secret_in_config", 0) in codes and ("private_host", 1) in codes and ("private_host", 2) in codes
    assert ("insecure_base", 3) in codes
    assert FAKE_SECRET not in r.text
    ok = c.post("/api/connect/upstreams/validate", json={"table": TABLE}).json()
    assert ok["ok"] and [x["host"] for x in ok["rows"]] == ["api.anthropic.com", "api.openai.com"]


def test_file_references_are_not_writable_from_the_page(state, monkeypatch):
    app, _ = _app(monkeypatch)
    c = _client(app)
    t = {"upstreams": [{**ROW, "key": {"file": "C:/Users/x/.ssh/id_rsa"}}]}
    v = c.post("/api/connect/upstreams/validate", json={"table": t}).json()
    assert not v["ok"] and {"code": "file_ref_not_editable", "index": 0} in v["issues"]
    r = c.put("/api/connect/upstreams/config", json={"table": t, "expected_version": None})
    assert r.status_code == 422 and not (state / "upstreams.json").exists()


# ── writes ──

def test_save_audit_first_atomic_backup_and_restart_required(state, monkeypatch):
    app, db = _app(monkeypatch)
    c = _client(app)
    r = c.put("/api/connect/upstreams/config", json={"table": TABLE, "expected_version": None})
    assert r.status_code == 200, r.text
    body = r.json()
    p = state / "upstreams.json"
    assert body["restart_required"] is True and body["version"] == _ver(p)
    assert json.loads(p.read_text(encoding="utf-8")) == TABLE
    t2 = {"upstreams": [ROW]}
    r2 = c.put("/api/connect/upstreams/config", json={"table": t2, "expected_version": body["version"]})
    assert r2.status_code == 200
    backups = [f.name for f in state.iterdir() if upstreams_api.BACKUP_RE.fullmatch(f.name)]
    assert len(backups) == 1 and json.loads((state / backups[0]).read_text(encoding="utf-8")) == TABLE
    assert _actions(db) == ["upstreams_save", "upstreams_save"]
    assert not [f for f in state.iterdir() if f.name.endswith(".tmp")]


def test_save_stale_version_409_nothing_written(state, monkeypatch):
    app, db = _app(monkeypatch)
    c = _client(app)
    (state / "upstreams.json").write_text(json.dumps(TABLE), encoding="utf-8")
    r = c.put("/api/connect/upstreams/config", json={"table": {"upstreams": [ROW]}, "expected_version": "sha256:" + "0" * 64})
    assert r.status_code == 409 and r.json()["error"] == "stale"
    assert json.loads((state / "upstreams.json").read_text(encoding="utf-8")) == TABLE
    assert _actions(db) == []


def test_audit_unavailable_means_nothing_changes(state, monkeypatch):
    app, _ = _app(monkeypatch, db=_Db(fail_audit=True))
    c = _client(app)
    r = c.put("/api/connect/upstreams/config", json={"table": TABLE, "expected_version": None})
    assert r.status_code == 503 and not (state / "upstreams.json").exists()


def test_invalid_table_422_and_env_file_409(state, monkeypatch, tmp_path):
    app, _ = _app(monkeypatch)
    c = _client(app)
    r = c.put("/api/connect/upstreams/config", json={"table": {"upstreams": []}, "expected_version": None})
    assert r.status_code == 422 and r.json()["issues"][0]["code"] == "no_upstreams"
    monkeypatch.setenv("CC_UPSTREAMS_FILE", str(tmp_path / "op.yaml"))
    r = c.put("/api/connect/upstreams/config", json={"table": TABLE, "expected_version": None})
    assert r.status_code == 409 and r.json()["error"] == "env_file_in_use"


def test_remove_table_keeps_a_backup(state, monkeypatch):
    app, db = _app(monkeypatch)
    c = _client(app)
    v = c.put("/api/connect/upstreams/config", json={"table": TABLE, "expected_version": None}).json()["version"]
    r = c.put("/api/connect/upstreams/config", json={"table": None, "expected_version": v})
    assert r.status_code == 200 and r.json()["removed"] is True
    assert not (state / "upstreams.json").exists()
    assert len(c.get("/api/connect/upstreams/versions").json()["versions"]) == 1
    assert _actions(db) == ["upstreams_save", "upstreams_remove"]


def test_revert_restores_and_refuses_traversal(state, monkeypatch):
    app, db = _app(monkeypatch)
    c = _client(app)
    v1 = c.put("/api/connect/upstreams/config", json={"table": TABLE, "expected_version": None}).json()["version"]
    v2 = c.put("/api/connect/upstreams/config", json={"table": {"upstreams": [ROW]}, "expected_version": v1}).json()["version"]
    name = c.get("/api/connect/upstreams/versions").json()["versions"][0]["name"]
    for bad in ("../upstreams.json", "..\\clients.json", "/etc/passwd", "upstreams.json.bak.x", "clients.json.bak.20260101T000000000000Z"):
        assert c.post("/api/connect/upstreams/revert", json={"name": bad, "expected_version": v2}).status_code == 400
    r = c.post("/api/connect/upstreams/revert", json={"name": name, "expected_version": v2})
    assert r.status_code == 200
    assert json.loads((state / "upstreams.json").read_text(encoding="utf-8")) == TABLE
    assert _actions(db)[-1] == "upstreams_revert"


def test_write_rate_limit(state, monkeypatch):
    app, _ = _app(monkeypatch)
    c = _client(app)
    codes = [c.put("/api/connect/upstreams/config", json={"table": {"upstreams": []}, "expected_version": None}).status_code
             for _ in range(upstreams_api.WRITES_PER_MIN + 1)]
    assert codes[-1] == 429 and 429 not in codes[:-1]


# ── the connectivity test: guard ──

class _Sock:
    def __init__(self, reply=b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n"):
        self.sent, self.reply = b"", reply

    def settimeout(self, t):
        pass

    def sendall(self, b):
        self.sent += b

    def makefile(self, mode, *a, **k):
        import io
        return io.BytesIO(self.reply)

    def close(self):
        pass


def _fakes(monkeypatch, answers, sock=None, tls_fail=False):
    seen = {"resolved": [], "connected": [], "tls": [], "sock": sock or _Sock()}

    def gai(host, port):
        seen["resolved"].append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in answers]

    def conn(ip, port, timeout):
        assert timeout <= upstreams_api.CONNECT_S
        seen["connected"].append((ip, port))
        return seen["sock"]

    def tls(s, host):
        seen["tls"].append(host)
        if tls_fail:
            import ssl
            raise ssl.SSLError("bad cert")
        return s
    monkeypatch.setattr(upstreams_api, "_getaddrinfo", gai)
    monkeypatch.setattr(upstreams_api, "_connect", conn)
    monkeypatch.setattr(upstreams_api, "_tls", tls)
    return seen


def test_test_saved_row_pinned_no_credentials_fields_only(state, monkeypatch, no_net):
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_SECRET)
    app, db = _app(monkeypatch)
    c = _client(app)
    c.put("/api/connect/upstreams/config", json={"table": TABLE, "expected_version": None})
    seen = _fakes(monkeypatch, ["162.159.140.245"])
    r = c.post("/api/connect/upstreams/test", json={"id": "openai"})
    assert r.status_code == 200, r.text
    b = r.json()
    assert set(b) == {"id", "source", "reachable", "tls", "http_status_class", "latency_ms", "error_class"}
    assert b["reachable"] is True and b["tls"] == "ok" and b["http_status_class"] == "4xx" and b["error_class"] is None
    assert seen["connected"] == [("162.159.140.245", 443)] and seen["tls"] == ["api.openai.com"]
    sent = seen["sock"].sent.decode()
    assert sent.startswith("HEAD / HTTP/1.1\r\n") and "Host: api.openai.com\r\n" in sent
    assert "authorization" not in sent.lower() and "x-api-key" not in sent.lower() and FAKE_SECRET not in sent
    assert "Unauthorized" not in r.text
    assert _actions(db)[-2:] == ["upstreams_test", "upstreams_test_result"]
    mine = [r for r in db.rows if str(r.get("action", "")).startswith("upstreams_test")]
    assert "row=openai" in mine[-1]["detail"] and "reachable=True" in mine[-1]["detail"]
    assert "api.openai.com" not in str(mine) and FAKE_SECRET not in str(db.rows)


@pytest.mark.parametrize("answers", [["10.0.0.7"], ["127.0.0.1"], ["169.254.169.254"], ["100.100.100.200"],
                                     ["::ffff:10.0.0.1"], ["fe80::1"], ["162.159.140.245", "192.168.1.9"], ["192.0.2.10"]])
def test_test_refuses_private_metadata_loopback_and_rebinding_answers(state, monkeypatch, no_net, answers):
    app, _ = _app(monkeypatch)
    c = _client(app)
    c.put("/api/connect/upstreams/config", json={"table": TABLE, "expected_version": None})
    seen = _fakes(monkeypatch, answers)
    b = c.post("/api/connect/upstreams/test", json={"id": "anthropic"}).json()
    assert b["reachable"] is False and b["error_class"] == "refused_address"
    assert seen["connected"] == []  # nothing was contacted


def test_test_candidate_row_validated_first_and_host_literals_refused(state, monkeypatch, no_net):
    app, _ = _app(monkeypatch)
    c = _client(app)
    seen = _fakes(monkeypatch, ["162.159.140.245"])
    for base in ("https://169.254.169.254", "https://10.1.2.3", "https://localhost", "http://127.0.0.1:8080",
                 "https://metadata.google.internal", "https://2130706433", "https://user@api.openai.com"):
        r = c.post("/api/connect/upstreams/test", json={"row": {"id": "cand", "base": base, "family": "openai_chat"}})
        assert r.status_code == 422, base
    # an unknown host is a valid shape but refused by the provider registry: never contacted
    r = c.post("/api/connect/upstreams/test", json={"row": {"id": "cand", "base": "https://evil.example.net", "family": "openai_chat"}})
    assert r.status_code == 422 and r.json()["error"] == "row_refused"
    assert seen["connected"] == []
    # extra keys (a host from the body) are refused outright
    assert c.post("/api/connect/upstreams/test", json={"id": "anthropic", "host": "10.0.0.1"}).status_code == 400
    assert c.post("/api/connect/upstreams/test", json={"id": "anthropic", "row": ROW}).status_code == 400


def test_test_redirect_is_reported_never_followed(state, monkeypatch, no_net):
    app, _ = _app(monkeypatch)
    c = _client(app)
    seen = _fakes(monkeypatch, ["162.159.140.245"], sock=_Sock(b"HTTP/1.1 302 Found\r\nLocation: http://169.254.169.254/\r\n\r\n"))
    b = c.post("/api/connect/upstreams/test", json={"row": ROW}).json()
    assert b["http_status_class"] == "3xx" and len(seen["connected"]) == 1 and "169.254" not in json.dumps(b)


def test_test_tls_failure_and_dns_failure(state, monkeypatch, no_net):
    app, _ = _app(monkeypatch)
    c = _client(app)
    _fakes(monkeypatch, ["162.159.140.245"], tls_fail=True)
    b = c.post("/api/connect/upstreams/test", json={"row": ROW}).json()
    assert b["reachable"] is True and b["tls"] == "failed" and b["error_class"] == "tls_failed"
    upstreams_api.reset_limits()

    def gai(host, port):
        raise socket.gaierror("no")
    monkeypatch.setattr(upstreams_api, "_getaddrinfo", gai)
    b = c.post("/api/connect/upstreams/test", json={"row": ROW}).json()
    assert b["reachable"] is False and b["error_class"] == "dns_failed"


def test_test_rate_limits_per_row_and_per_actor(state, monkeypatch, no_net):
    app, _ = _app(monkeypatch)
    c = _client(app)
    _fakes(monkeypatch, ["162.159.140.245"])
    assert c.post("/api/connect/upstreams/test", json={"row": ROW}).status_code == 200
    r = c.post("/api/connect/upstreams/test", json={"row": ROW})
    assert r.status_code == 429 and r.json()["error"] == "row_rate_limited"
    codes = [c.post("/api/connect/upstreams/test", json={"row": {**ROW, "id": f"r{i}"}}).status_code for i in range(12)]
    assert 429 in codes and codes.count(200) == upstreams_api.TESTS_PER_MIN - 2  # the first test and the refused one count


def test_test_audit_unavailable_means_no_network(state, monkeypatch, no_net):
    app, _ = _app(monkeypatch, db=_Db(fail_audit=True))
    c = _client(app)
    seen = _fakes(monkeypatch, ["162.159.140.245"])
    assert c.post("/api/connect/upstreams/test", json={"row": ROW}).status_code == 503
    assert seen["connected"] == [] and seen["resolved"] == []


def test_test_sandbox_loopback_only_to_loopback(state, monkeypatch, no_net):
    monkeypatch.setenv("CC_SANDBOX", "1")
    app, _ = _app(monkeypatch)
    c = _client(app)
    seen = _fakes(monkeypatch, ["127.0.0.1"], sock=_Sock(b"HTTP/1.1 200 OK\r\n\r\n"))
    row = {"id": "fake", "base": "http://127.0.0.1:8089", "family": "anthropic"}
    b = c.post("/api/connect/upstreams/test", json={"row": row}).json()
    assert b["reachable"] is True and b["tls"] == "n/a" and seen["connected"] == [("127.0.0.1", 8089)]
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    upstreams_api.reset_limits()
    b = c.post("/api/connect/upstreams/test", json={"row": row}).json()
    assert b["error_class"] == "refused_by_outbound_policy"


def test_resolve_pinned_unit_cases(monkeypatch):
    monkeypatch.setattr(upstreams_api, "_getaddrinfo", lambda h, p: [(0, 0, 0, "", ("8.8.8.8", p))])
    assert upstreams_api.resolve_pinned("dns.example", 443, False) == ["8.8.8.8"]
    for lit in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "64:ff9b::a00:1", "2002:a00:1::1", "0.0.0.0"):
        with pytest.raises(upstreams_api.Refused):
            upstreams_api.resolve_pinned(lit, 443, False)
    with pytest.raises(upstreams_api.Refused):
        upstreams_api.resolve_pinned("8.8.8.8", 80, True)  # loopback-only rows reach loopback only


# ── fix round M1 / S1 / S3: env names, reserved hosts, ports, pinned literal ──

@pytest.mark.parametrize("name,ok", [("CC_ADMIN_PASSWORD", False), ("CC_SECRET_KEY", False), ("DATABASE_URL", False),
                                     ("PGPASSWORD", False), ("MY_DSN", False), ("APP_SECRET", False), ("SECRET_KEY", False),
                                     ("PG_API_KEY", False), ("openai_api_key", False), ("A" * 60 + "_API_KEY", False),
                                     ("OPENAI_API_KEY", True), ("AWS_SECRET_ACCESS_KEY", True), ("AWS_ACCESS_KEY_ID", True),
                                     ("GROQ_TOKEN", True)])
def test_env_reference_names(state, monkeypatch, name, ok):
    app, _ = _app(monkeypatch)
    c = _client(app)
    for t in ({"upstreams": [{**ROW, "key": {"env": name}}]}, {"upstreams": [{**ROW, "refs": {"team": {"env": name}}}]}):
        v = c.post("/api/connect/upstreams/validate", json={"table": t}).json()
        assert (not any(i["code"] == "env_ref_not_allowed" for i in v["issues"])) is ok, (name, v)
        r = c.put("/api/connect/upstreams/config", json={"table": t, "expected_version": None})
        assert (r.status_code == 200) is ok, (name, r.text)
        if ok:
            (state / "upstreams.json").unlink()
        upstreams_api.reset_limits()


def test_revert_of_a_backup_with_a_refused_env_name_is_refused(state, monkeypatch):
    app, _ = _app(monkeypatch)
    c = _client(app)
    v = c.put("/api/connect/upstreams/config", json={"table": TABLE, "expected_version": None}).json()["version"]
    name = "upstreams.json.bak.20260101T000000000000Z"
    (state / name).write_text(json.dumps({"upstreams": [{**ROW, "key": {"env": "CC_ADMIN_PASSWORD"}}]}), encoding="utf-8")
    r = c.post("/api/connect/upstreams/revert", json={"name": name, "expected_version": v})
    assert r.status_code == 422 and r.json()["issues"][0]["code"] == "env_ref_not_allowed"
    assert json.loads((state / "upstreams.json").read_text(encoding="utf-8")) == TABLE


def test_reserved_hosts_refused_on_save_and_in_the_test(state, monkeypatch, no_net):
    app, _ = _app(monkeypatch)
    c = _client(app)
    seen = _fakes(monkeypatch, ["162.159.140.245"])
    for base in ("https://x.test", "https://api.example", "https://a.invalid", "https://b.localhost"):
        t = {"upstreams": [{**ROW, "base": base}]}
        r = c.put("/api/connect/upstreams/config", json={"table": t, "expected_version": None})
        assert r.status_code == 422, base
        assert c.post("/api/connect/upstreams/test", json={"row": t["upstreams"][0]}).status_code == 422, base
    assert upstreams_api.probe({"scheme": "https", "host": "x.test"})["error_class"] == "reserved_host"
    assert seen["connected"] == []


def test_test_port_not_allowed(state, monkeypatch, no_net):
    seen = _fakes(monkeypatch, ["162.159.140.245"])
    assert upstreams_api.probe({"scheme": "https", "host": "api.anthropic.com:22"})["error_class"] == "port_not_allowed"
    assert seen["connected"] == [] and seen["resolved"] == []


def test_connect_gets_the_pinned_literal_and_tls_the_name(state, monkeypatch, no_net):
    seen = _fakes(monkeypatch, ["162.159.140.245"])
    out = upstreams_api.probe({"scheme": "https", "host": "api.anthropic.com"})
    assert out["reachable"] and seen["resolved"] == ["api.anthropic.com"]
    assert seen["connected"] == [("162.159.140.245", 443)] and seen["tls"] == ["api.anthropic.com"]
