"""Data sources route and chip (plan 2026-11-05-sources-and-path): the route on the real dashboard app against a fake
proxy that answers /__cc_live, /__cc_ready and /__cc_status, the facts the route gathers from Postgres, the silent-after
settings, and the declared permission and scope. No real proxy, provider or key."""
from __future__ import annotations

import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

fastapi = pytest.importorskip("fastapi")
from context_compiler import sources_api  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402


class _FakeProxy:
    """A loopback server with canned answers; `live`/`ready` None mean 'refuse the connection by not serving'."""

    def __init__(self, status=None, ready=(200, {"ready": True, "checks": []})):
        outer = self
        self.status, self.ready = status if status is not None else {}, ready

        class H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                path = self.path.split("?")[0]
                code, body = {"/__cc_live": (200, {"live": True}), "/__cc_ready": outer.ready,
                              "/__cc_status": (200, outer.status)}.get(path, (404, {}))
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class _Db:
    read_only = False

    def reap_stale_spans(self, *a, **k):
        return 0

    def log_audit(self, **kw):
        pass


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(server, "_get_db", lambda dsn: _Db())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    for name in sources_api.SETTING_ENV.values():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CC_PROXY_URL", "http://127.0.0.1:9")  # nothing listens: never the real proxy on 8760
    return server.create_app("")


def _get(app, role=Role.VIEWER):
    u = make_user(app, role)
    return local_client(app).get("/api/sources", headers=auth(u.token))


def _src(d, sid):
    return next(s for s in d["sources"] if s["id"] == sid)


def test_embedded_mode_excludes_proxy_without_hiding_host_state(app, monkeypatch):
    app.state.execution_mode = "embedded"
    def unexpected_probe(*args, **kwargs):
        raise AssertionError("embedded-only deployment must not probe a proxy")
    monkeypatch.setattr(sources_api, "probe_proxy", unexpected_probe)
    d = _get(app).json()
    assert d["execution_mode"] == "embedded"
    assert _src(d, "proxy")["state"] == "off"
    assert "Not used in embedded mode" in _src(d, "proxy")["text"]
    assert _src(d, "embedded")["state"] != "ok"
    assert d["chip"]["label"] != "Source down"


def test_route_is_declared_with_read_permission_and_workspace_scope():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES
    assert ROUTE_PERMISSIONS[("GET", "/api/sources")] == "read"
    assert ROUTE_SCOPES[("GET", "/api/sources")] == "workspace"
    assert ROUTE_PERMISSIONS[("GET", "/api/path-split")] == "read"
    assert ROUTE_SCOPES[("GET", "/api/path-split")] == "workspace"


def test_a_proxy_nobody_ever_used_that_does_not_answer_is_not_configured_never_down(app):
    r = _get(app)
    assert r.status_code == 200
    d = r.json()
    assert _src(d, "proxy")["state"] == "not_configured" and _src(d, "proxy")["reason"] == "never_seen"
    assert d["chip"]["colour"] == "grey"
    assert {s["id"] for s in d["sources"]} == {"proxy", "embedded", "mcp", "a2a", "otel", "debug"}
    assert d["last_seen_via"] is None


def test_a_running_proxy_reports_version_loader_and_gateway_state(app, monkeypatch):
    now = time.time()
    status = {"version": {"version": "0.2.0-alpha.1", "core": "0.2.0-alpha.1", "commit": "abc", "match": True},
              "loader": {"failures": 0}, "mcp_gateway": {"enabled": False}, "a2a_gateway": {"enabled": False},
              "otel": {"enabled": False, "available": False, "reason": "disabled"}, "debug": {"enabled": False},
              "recent_clients": [{"ts": now - 5, "workspace": "ws_default", "route": "/v1/messages", "status": 200,
                                  "client": "x", "model": "m", "token_id": ""}]}
    p = _FakeProxy(status)
    try:
        monkeypatch.setenv("CC_PROXY_URL", p.url)
        d = _get(app).json()
    finally:
        p.close()
    proxy = _src(d, "proxy")
    assert proxy["state"] == "ok" and proxy["detail"]["version"] == "0.2.0-alpha.1" and proxy["detail"]["core_match"] is True
    assert proxy["detail"]["last_request_at"] is not None
    assert _src(d, "mcp")["state"] == "off" and _src(d, "a2a")["state"] == "off"
    assert _src(d, "otel")["state"] == "not_configured" and _src(d, "debug")["state"] == "off"
    assert d["chip"]["colour"] == "green"
    assert d["last_seen_via"]["path"] == "proxy"


def test_a_proxy_that_is_up_but_not_ready_turns_the_chip_red_with_the_reason(app, monkeypatch):
    p = _FakeProxy({}, ready=(503, {"ready": False, "checks": ["db_unreachable"]}))
    try:
        monkeypatch.setenv("CC_PROXY_URL", p.url)
        d = _get(app).json()
    finally:
        p.close()
    assert _src(d, "proxy")["state"] == "down" and "db_unreachable" in _src(d, "proxy")["text"]
    assert d["chip"]["colour"] == "red" and d["chip"]["source"] == "proxy"


def test_loader_failures_core_mismatch_and_debug_on_are_amber_warnings(app, monkeypatch):
    status = {"version": {"match": False}, "loader": {"failures": 3}, "debug": {"enabled": True},
              "otel": {"enabled": True, "available": True}}
    p = _FakeProxy(status)
    try:
        monkeypatch.setenv("CC_PROXY_URL", p.url)
        d = _get(app).json()
    finally:
        p.close()
    assert {w["code"] for w in d["warnings"]} == {"loader_failures", "core_mismatch", "debug_on"}
    assert d["chip"]["colour"] == "amber"
    assert _src(d, "otel")["state"] == "ok"


def test_silent_after_setting_is_read_from_the_environment_and_clamped(monkeypatch):
    monkeypatch.setenv("CC_SOURCES_PROXY_SILENT_S", "600")
    monkeypatch.setenv("CC_SOURCES_EMBEDDED_SILENT_S", "nonsense")
    s = sources_api.settings_from_env(__import__("os").environ)
    assert s == {"proxy_silent_s": 600.0}
    facts = {"now": 10_000.0, "settings": {**s, "gateway_silent_s": 1}, "proxy": {"reachable": True, "live": True, "ready": True,
             "last_request_at": 10_000.0 - 3000.0}}
    v = json.loads(sources_api._core.sources_verdict(json.dumps(facts)))
    assert v["settings"]["proxy_silent_s"] == 600.0 and v["settings"]["gateway_silent_s"] == 60.0  # clamped to the floor
    assert next(x for x in v["sources"] if x["id"] == "proxy")["state"] == "silent"
    assert v["chip"]["colour"] == "amber"


def test_the_route_answer_carries_no_host_ids_urls_or_secrets(app, monkeypatch):
    p = _FakeProxy({"otel": {"enabled": True, "available": False, "reason": "no exporter"}})
    try:
        monkeypatch.setenv("CC_PROXY_URL", p.url)
        text = json.dumps(_get(app).json())
    finally:
        p.close()
    assert p.url not in text and "127.0.0.1" not in text


@requires_postgres
def test_facts_from_postgres_hosts_placement_calls_and_paths():
    """Shared-mode facts: embedded hosts of this workspace only, embedded calls from runs that carry the path, the
    gateway tables, and the newest activity per path."""
    from context_compiler import catalog_store, runtime_store
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import _RUN_DEFAULTS, UPSERT_RUN_SQL
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    with scratch_dsn("t_src") as dsn:
        PostgresSink(dsn, pool_size=1).close()  # the full schema
        db = _DashboardDB(dsn)
        try:
            with psycopg.connect(dsn, autocommit=True) as c:
                catalog_store.ensure_schema(c)
                c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_a', 'org_default', 'A') "
                          "ON CONFLICT DO NOTHING")
                for host, ws, age in (("h1", "ws_a", 60), ("h2", "ws_a", 3 * 86400)):
                    c.execute("INSERT INTO cc_runtime_hosts (host_id, workspace_id, principal_id, sdk_language, sdk_version, "
                              "last_seen) VALUES (%s, %s, 'p', 'python', '1.2.3', NOW() - make_interval(secs => %s))",
                              (host, ws, age))
                run = str(uuid.uuid4())
                now = time.time()
                c.execute(UPSERT_RUN_SQL, {**_RUN_DEFAULTS, "run_id": run, "parent_run_id": None, "started_at": now,
                                           "ended_at": now, "requests": 1, "path": "embedded"})
                c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s::uuid, 'ws_a', 'p')",
                          (run,))
                c.execute("INSERT INTO cc_llm_usage (agent_id, model, input_tokens, output_tokens, run_id) "
                          "VALUES ('', 'claude-haiku-4-5', 10, 1, %s::uuid)", (run,))
            probed = {"reachable": True, "live": True, "ready": True, "ready_checks": [],
                      "status": {"mcp_gateway": {"enabled": True}, "a2a_gateway": {"enabled": False}}}
            facts, details, paths = sources_api.gather({}, "shared", "ws_a", db, probed, time.time(), "proxy_only", True)
            assert facts["embedded"]["hosts_ever"] == 2 and facts["embedded"]["hosts_24h"] == 1
            assert facts["embedded"]["calls_24h"] == 1 and details["embedded"]["languages"] == ["python"]
            assert details["embedded"]["sdk_versions"] == ["1.2.3"]
            assert facts["proxy"]["ever_seen"] is True and facts["proxy"]["last_request_at"] is not None
            assert set(paths) >= {"embedded", "proxy"}
            other = sources_api.gather({}, "shared", "ws_other", db, probed, time.time(), "proxy_or_embedded", True)[0]
            assert other["embedded"]["hosts_ever"] == 0 and other["embedded"]["calls_24h"] == 0
            v = sources_api.payload(facts, details, paths, "shared", "ws_a")
            assert [w["code"] for w in v["warnings"]] == ["placement_mismatch"]  # proxy_only, but embedded calls appear
            assert v["chip"]["colour"] == "amber"
            assert next(s for s in v["sources"] if s["id"] == "mcp")["state"] == "idle"
            v2 = sources_api.payload(*sources_api.gather({}, "shared", "ws_other", db, probed, time.time(), "proxy_or_embedded", True),
                                     "shared", "ws_other")
            assert [w["code"] for w in v2["warnings"]] == ["placement_unused"]  # the reverse: only a note
            assert next(s for s in v2["sources"] if s["id"] == "embedded")["state"] == "not_configured"
        finally:
            db._pool.close()
