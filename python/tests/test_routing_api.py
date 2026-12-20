"""Routing and clients page (docs/handoff/routing-page): GET /api/connect/routing on the real dashboard app with a fake
proxy status (injected), the effective client table through the real Rust core, the declared permission and scope, the
redaction of anything credential-shaped. No real proxy, provider or key: every secret-looking value below is made up."""
from __future__ import annotations

import time

import pytest

fastapi = pytest.importorskip("fastapi")
from context_compiler import client_profiles  # noqa: E402
from context_compiler.dashboard import routing_api, server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402

FAKE_SECRET = "sk-ant-" + "x" * 30  # made up; must never come back


class _Db:
    read_only = False

    def reap_stale_spans(self, *a, **k):
        return 0

    def log_audit(self, **kw):
        pass


@pytest.fixture(autouse=True)
def _table(monkeypatch):
    monkeypatch.delenv("CC_CLIENTS_FILE", raising=False)
    monkeypatch.delenv("CC_UPSTREAMS_FILE", raising=False)
    monkeypatch.delenv("CC_UPSTREAM", raising=False)
    client_profiles.reset()
    routing_api.clear_cache()
    yield
    client_profiles.reset()
    routing_api.clear_cache()


def _app(monkeypatch, status):
    monkeypatch.setattr(server, "_get_db", lambda dsn: _Db())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    monkeypatch.setenv("CC_PROXY_URL", "http://127.0.0.1:9")  # nothing listens: never the real proxy
    monkeypatch.setattr(routing_api, "read_status", lambda env: status)
    return server.create_app("")


def _get(app, role=Role.VIEWER):
    u = make_user(app, role)
    return local_client(app).get("/api/connect/routing", headers=auth(u.token))


def _client(d, cid):
    return next(c for c in d["clients"] if c["id"] == cid)


def test_route_is_declared_read_and_org_scope():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES
    assert ROUTE_PERMISSIONS[("GET", "/api/connect/routing")] == "read"
    assert ROUTE_SCOPES[("GET", "/api/connect/routing")] == "install"
    assert routing_api.ROUTES == (("GET", "/api/connect/routing"),)


def test_builtin_profiles_and_single_upstream_when_routed_mode_is_off(monkeypatch):
    now = time.time()
    st = {"clients": {"digest": client_profiles.effective()["digest"], "profiles": 2, "default_applied": False,
                      "last_audit": None},
          "recent_clients": [{"ts": now - 30, "route": "/v1/messages", "client": "claude-cli/2.1.0 (external, cli)",
                              "status": 200, "workspace": "ws_default"},
                             {"ts": now - 10, "route": "/v1/messages", "client": "claude-cli/2.1.0", "status": 200,
                              "workspace": "ws_default"},
                             {"ts": now - 5, "route": "/v1/chat/completions", "client": "curl/8", "status": 200,
                              "workspace": "ws_default"}]}
    r = _get(_app(monkeypatch, st))
    assert r.status_code == 200
    d = r.json()
    assert d["available"] is True and d["proxy"]["reachable"] is True
    assert [c["id"] for c in d["clients"]][:2] == ["claude_code", "codex"] and d["clients"][-1]["id"] == "default"
    cc = _client(d, "claude_code")
    assert cc["level"] == "O2" and cc["source"] == "built_in" and cc["upstream"] == "anthropic"
    assert cc["auth"] == "passthrough" and cc["match"] == {"routes": ["/v1/messages"], "user_agent": ["claude-cli"]}
    assert cc["tools"]["mode"] == "gate" and cc["mcp"]["mode"] == "deny"
    es = _client(d, "embedded_sdk")
    assert [c["id"] for c in d["clients"]][:3] == ["claude_code", "codex", "embedded_sdk"]
    assert es["label"] == "Embedded SDK" and cc["label"] == "Claude Code" and es["source"] == "built_in"
    assert es["match"] == {"routes": [], "user_agent": []} and es["upstream"] is None and es["tools"]["mode"] == "gate"
    assert cc["activity"]["recent"] == 2 and abs(cc["activity"]["last_seen"] - (now - 10)) < 1
    assert _client(d, "codex")["level"] == "O1" and _client(d, "codex")["activity"]["recent"] == 0
    dflt = _client(d, "default")
    assert dflt["applies"] is False and dflt["activity"]["recent"] == 1  # unmatched: keeps global behaviour
    assert d["table"]["matches_proxy"] is True and d["table"]["file_configured"] is False
    assert d["routing"]["mode"] == "single" and d["routing"]["single"]["host"] == "api.anthropic.com"
    assert d["routing"]["codex_routed"] is False


def test_routed_mode_rows_with_health_and_refusals(monkeypatch):
    st = {"clients": {"digest": "sha256:other"},
          "upstreams": {"ok": True, "issues": [],
                        "upstreams": [{"id": "anthropic", "host": "api.anthropic.com", "family": "anthropic",
                                       "enabled": True, "refusal": None, "key_configured": True, "circuit": "closed",
                                       "last_error_class": None},
                                      {"id": "openai", "host": "user:" + FAKE_SECRET + "@api.openai.com",
                                       "family": "openai_responses", "enabled": False, "refusal": "gateway_host",
                                       "key_configured": False, "circuit": "open",
                                       "last_error_class": "ConnectionRefusedError"}],
                        "upstream_rows_refused": {"count": 1, "reasons": {"gateway_host": 1}}}}
    d = _get(_app(monkeypatch, st)).json()
    rt = d["routing"]
    assert rt["mode"] == "routed" and rt["codex_routed"] is True
    rows = {u["id"]: u for u in rt["upstreams"]}
    assert rows["anthropic"]["circuit"] == "closed" and rows["openai"]["circuit"] == "open"
    assert rows["openai"]["host"] is None  # userinfo in a host: dropped, never shown
    assert rows["openai"]["last_error_class"] == "ConnectionRefusedError" and rows["openai"]["enabled"] is False
    assert rt["refused"] == {"count": 1, "reasons": {"gateway_host": 1}}
    assert d["table"]["matches_proxy"] is False
    assert FAKE_SECRET not in r_text(d) and "key_configured" not in r_text(d)


def r_text(d):
    import json
    return json.dumps(d)


def test_proxy_unreachable_is_unknown_not_invented(monkeypatch):
    d = _get(_app(monkeypatch, None)).json()
    assert d["available"] is True and d["proxy"]["reachable"] is False
    assert d["routing"]["mode"] == "unknown" and d["table"]["matches_proxy"] is None
    assert all(c["activity"] is None for c in d["clients"])


def test_a_failed_read_says_so(monkeypatch):
    app = _app(monkeypatch, {})
    monkeypatch.setattr(routing_api.client_profiles, "effective", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    d = _get(app).json()
    assert d == {"available": False, "reason": "client_table_unreadable"}


def test_operator_file_profile_source_and_secrets_never_echoed(monkeypatch, tmp_path):
    f = tmp_path / "clients.yaml"
    f.write_text("schema: cc.clients/1\nclients:\n  claude_code:\n    level: O1\n  cursor:\n    level: O1\n"
                 "    auth: ref:team\n    match:\n      routes: [/v1/chat/completions]\n      user_agent: [cursor]\n"
                 "default_client:\n  level: O0\n", encoding="utf-8")
    monkeypatch.setenv("CC_CLIENTS_FILE", str(f))
    monkeypatch.setenv("CC_UPSTREAM", "https://u:" + FAKE_SECRET + "@proxy.example:8443/v1?key=" + FAKE_SECRET)
    client_profiles.reset()
    d = _get(_app(monkeypatch, {"clients": {}})).json()
    assert _client(d, "claude_code")["level"] == "O1" and _client(d, "claude_code")["source"] == "built_in_and_file"
    cur = _client(d, "cursor")
    assert cur["source"] == "file" and cur["auth"] == "ref:team"
    assert _client(d, "default")["applies"] is True and _client(d, "default")["source"] == "file"
    assert d["table"]["file_configured"] is True and d["table"]["file_name"] == "clients.yaml"
    assert str(tmp_path) not in r_text(d)  # a base name only, never the operator's directory
    assert d["routing"]["mode"] == "single" and d["routing"]["single"]["host"] == "proxy.example:8443"
    assert FAKE_SECRET not in r_text(d)


def test_redact_helpers():
    assert routing_api.safe_host("api.openai.com") == "api.openai.com"
    assert routing_api.safe_host("a@b.com") is None and routing_api.safe_host("h/x?k=1") is None
    assert routing_api.safe_text("ref:team") == "ref:team"
    assert routing_api.safe_text(FAKE_SECRET) is None and routing_api.safe_text("Bearer abc") is None


def test_answer_is_cached_for_15_seconds(monkeypatch):
    calls = []
    app = _app(monkeypatch, {})
    monkeypatch.setattr(routing_api, "read_status", lambda env: calls.append(1) or {})
    _get(app)
    _get(app)
    assert len(calls) == 1 and routing_api.CACHE_S == 15

def test_upstream_and_auth_reject_paths_but_keep_references():
    for bad in ("file:/home/u/creds/x", "/etc/secret", "a/b/c"):
        assert routing_api.safe_ref(bad) is None, bad
    for ok in ("env:NAME", "passthrough", "ref:team", "proxy_key", "openai"):
        assert routing_api.safe_ref(ok) == ok


def test_file_name_is_a_safe_base_name_on_either_separator():
    assert routing_api.file_label("C:\\ops\\cfg\\clients.yaml") == "clients.yaml"
    assert routing_api.file_label("/srv/cfg/clients.yaml") == "clients.yaml"
    assert routing_api.file_label("/srv/sk-" + "a" * 20 + ".json") == "(file)"
    assert routing_api.file_label("") is None


def test_ring_size_is_reported(monkeypatch):
    st = {"clients": {}, "recent_clients": [{"ts": time.time(), "route": "/v1/messages", "client": "x"}] * 3}
    d = _get(_app(monkeypatch, st)).json()
    assert d["activity_window"] == {"requests": 3}
