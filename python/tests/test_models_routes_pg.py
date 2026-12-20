"""Model connections and role bindings through the real app (local mode, scratch Postgres) against local stub servers that speak
the Ollama and OpenAI-compatible wire formats. No provider is ever reached and no real key exists: the key is a made-up value in
a test environment variable, and the tests prove it is never stored, returned or logged. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import http.server
import json
import threading

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from fastapi.routing import APIRoute  # noqa: E402

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import models_store as ms  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ROUTE_SCOPES, WORKSPACE  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402

READ = [("GET", "/api/models/schema"), ("GET", "/api/models/connections"), ("GET", "/api/models/connections/{connection_id}"), ("GET", "/api/models/bindings"),
        ("POST", "/api/models/bindings/check"), ("GET", "/api/models/roles/{role}/explain"), ("POST", "/api/models/slm-worth-it"), ("POST", "/api/models/cost-estimate")]
CONFIG = [("POST", "/api/models/connections"), ("PATCH", "/api/models/connections/{connection_id}"), ("DELETE", "/api/models/connections/{connection_id}"),
          ("POST", "/api/models/connections/{connection_id}/test"), ("POST", "/api/models/connections/{connection_id}/discover"),
          ("POST", "/api/models/discover-local"), ("PUT", "/api/models/bindings/{role}"), ("DELETE", "/api/models/bindings/{role}")]
KEY_ENV = "CC_MODEL_SECRET_TEST_MODELS"
SECRET = "made-up-test-key-value-9f8e7d6c5b4a"


class Stub:
    """One loopback server for both wire formats; records what it was sent (headers and body) so tests can assert on it."""
    seen: list = []
    key = SECRET
    status = 200

    def __init__(self):
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                outer.seen.append(("GET", self.path, {k.lower(): v for k, v in self.headers.items()}, b""))
                if self.path == "/api/tags":
                    return self._send(200, {"models": [{"name": "qwen2.5:3b", "size": 1900000000, "details": {"parameter_size": "3.1B"}}, {"name": "llama3.1:8b"}]})
                if self.path == "/v1/models":
                    return self._send(200, {"data": [{"id": "fake-model"}, {"id": "other"}]})
                self._send(404, {})

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length", 0)))
                outer.seen.append(("POST", self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                if outer.status != 200:
                    return self._send(outer.status, {"error": "x"})
                if self.path.startswith("/v1/chat/completions") and self.headers.get("authorization") != f"Bearer {outer.key}":
                    return self._send(401, {"error": "bad key"})
                self._send(200, {"ok": True, "choices": [{"message": {"content": "pong"}}]})

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def stub():
    s = Stub()
    Stub.seen, Stub.key, Stub.status = [], SECRET, 200
    yield s
    s.close()


@pytest.fixture
def world(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    monkeypatch.setenv(KEY_ENV, SECRET)
    monkeypatch.setenv("CC_PROXY_STORE_CONTENT", "1")
    with scratch_dsn("cc_test_models") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            store.apply_r2_migration(conn, [("root", "admin", True)])
            conn.commit()
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": True, "recording": {"store_content": True, "debug_log": False}})
        app = server.create_app(dsn)
        app.test_dsn = dsn
        admin, viewer = make_user(app, Role.ADMIN), make_user(app, Role.VIEWER)
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(admin.name, Role.ADMIN, True), (viewer.name, Role.VIEWER, True)], complete=False)
            wstore.set_member(conn, "ws_default", admin.name, "admin", "setup")
            wstore.set_member(conn, "ws_default", viewer.name, "user", "setup")
            conn.commit()
        yield app, auth(admin.token), auth(viewer.token)


def local_conn(stub, kind="ollama", **kw):
    return {"name": kw.pop("name", "local"), "provider": kind, "endpoint": f"http://127.0.0.1:{stub.port}", "data_class": "local", "models": ["fake-model"], **kw}


def test_every_route_is_registered_and_in_both_access_tables(world):
    app, _, _ = world
    served = {(m, r.path) for r in app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    for key in READ + CONFIG:
        assert key in served, key
        assert key in ROUTE_PERMISSIONS and key in ROUTE_SCOPES and ROUTE_SCOPES[key] == WORKSPACE, key
    assert all(ROUTE_PERMISSIONS[k] == "read" for k in READ) and all(ROUTE_PERMISSIONS[k] == "config" for k in CONFIG)


def test_a_viewer_reads_but_cannot_change(world, stub):
    app, admin, viewer = world
    c = local_client(app)
    cid = c.post("/api/models/connections", json=local_conn(stub), headers=admin).json()["connection"]["connection_id"]
    for method, path, body in (("POST", "/api/models/connections", local_conn(stub, name="y")), ("PATCH", f"/api/models/connections/{cid}", {"rev": 1}),
                               ("DELETE", f"/api/models/connections/{cid}", {}), ("POST", f"/api/models/connections/{cid}/test", {}),
                               ("POST", f"/api/models/connections/{cid}/discover", {}), ("POST", "/api/models/discover-local", {}),
                               ("PUT", "/api/models/bindings/classifier", {}), ("DELETE", "/api/models/bindings/classifier", {})):
        assert c.request(method, path, json=body, headers=viewer).status_code == 403, (method, path)
    for path in ("/api/models/schema", "/api/models/connections", f"/api/models/connections/{cid}", "/api/models/bindings", "/api/models/roles/judge/explain"):
        assert c.get(path, headers=viewer).status_code == 200, path
    assert not [s for s in Stub.seen if s[0] == "POST"], "a viewer's refused request must not reach the model"


def test_the_schema_route_feeds_every_dropdown_from_rust(world):
    app, admin, _ = world
    s = local_client(app).get("/api/models/schema", headers=admin).json()
    assert [r["id"] for r in s["roles"]] == ["upstream", "judge", "compressor", "classifier", "router", "embedder", "shadow"]
    assert {"ollama", "openai_compatible", "bedrock"} <= {p["id"] for p in s["providers"]}
    assert s["data_classes"] == ["local", "self_hosted", "third_party"] and s["can_write"] is True
    assert s["policy"]["content_policy"] == "full" and s["enforced_roles"] == []


def test_no_secret_value_stored(world, stub, caplog):
    app, admin, _ = world
    c = local_client(app)
    for bad in (SECRET, "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123", "AKIAABCDEFGHIJKLMNOP"):
        r = c.post("/api/models/connections", json={"name": "a", "provider": "anthropic", "credential": bad}, headers=admin)
        assert r.status_code == 422 and "secret" in r.text or "reference" in r.text, r.text
        assert bad not in r.text
    r = c.post("/api/models/connections", json={"name": "hosted", "provider": "openai", "credential": f"env:{KEY_ENV}", "models": ["gpt-4o"]}, headers=admin)
    assert r.status_code == 200, r.text
    assert r.json()["connection"]["credential_ref"] == f"env:{KEY_ENV}" and r.json()["connection"]["credential_resolves"] is True
    import psycopg
    with psycopg.connect(app.test_dsn) as conn:
        dump = json.dumps([list(map(str, row)) for t in ("cc_model_connections", "cc_audit_log") for row in conn.execute(f"SELECT * FROM {t}").fetchall()])
    assert SECRET not in dump and "sk-ant" not in dump and "AKIA" not in dump
    assert SECRET not in caplog.text


def test_the_test_button_is_content_free_and_never_leaks_the_key(world, stub):
    app, admin, _ = world
    c = local_client(app)
    cid = c.post("/api/models/connections", json={**local_conn(stub, "openai_compatible"), "credential": f"env:{KEY_ENV}"}, headers=admin).json()["connection"]["connection_id"]
    r = c.post(f"/api/models/connections/{cid}/test", json={}, headers=admin)
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert res["ok"] is True and res["error_class"] == "ok" and res["latency_bucket"] in ("fast", "ok", "slow", "very_slow")
    assert SECRET not in r.text
    post = [s for s in Stub.seen if s[0] == "POST"][-1]
    assert post[1] == "/v1/chat/completions" and post[2].get("authorization") == f"Bearer {SECRET}"
    assert json.loads(post[3])["messages"] == [{"role": "user", "content": "ping"}], "only the synthetic word is ever sent"
    # the outcome is remembered on the row, content-free
    got = c.get(f"/api/models/connections/{cid}", headers=admin).json()["connection"]
    assert got["last_test"]["ok"] is True and "reply" not in json.dumps(got["last_test"])
    # a wrong key is classified, not echoed
    Stub.key = "another"
    res = c.post(f"/api/models/connections/{cid}/test", json={}, headers=admin).json()["result"]
    assert res["ok"] is False and res["error_class"] == "auth" and SECRET not in json.dumps(res)
    # an unset reference is reported without a call
    n = len(Stub.seen)
    c.patch(f"/api/models/connections/{cid}", json={"rev": 1, "credential": "env:CC_MODEL_SECRET_TEST_UNSET"}, headers=admin)
    res = c.post(f"/api/models/connections/{cid}/test", json={}, headers=admin).json()["result"]
    assert res["error_class"] == "credential_missing" and len(Stub.seen) == n
    # unreachable
    stub.close()
    c.patch(f"/api/models/connections/{cid}", json={"rev": 2, "credential": ""}, headers=admin)
    res = c.post(f"/api/models/connections/{cid}/test", json={}, headers=admin).json()["result"]
    assert res["error_class"] == "unreachable"


def test_discovery_lists_models_from_a_local_ollama_and_an_openai_endpoint(world, stub):
    app, admin, _ = world
    c = local_client(app)
    cid = c.post("/api/models/connections", json=local_conn(stub, "ollama", name="o"), headers=admin).json()["connection"]["connection_id"]
    m = c.post(f"/api/models/connections/{cid}/discover", json={}, headers=admin).json()["models"]
    assert [x["id"] for x in m] == ["llama3.1:8b", "qwen2.5:3b"] and m[1]["params_b"] == 3.1
    cid2 = c.post("/api/models/connections", json=local_conn(stub, "openai_compatible", name="p"), headers=admin).json()["connection"]["connection_id"]
    assert [x["id"] for x in c.post(f"/api/models/connections/{cid2}/discover", json={}, headers=admin).json()["models"]] == ["fake-model", "other"]


def test_role_bindings_obey_the_data_handling_guard(world, stub):
    app, admin, _ = world
    c = local_client(app)
    local = c.post("/api/models/connections", json=local_conn(stub, "ollama", name="loc", models=["qwen2.5:3b"]), headers=admin).json()["connection"]["connection_id"]
    hosted = c.post("/api/models/connections", json={"name": "hosted", "provider": "openai", "credential": f"env:{KEY_ENV}", "models": ["gpt-4o"],
                                                    "cost_table": {"gpt-4o": {"price_in": 2.5, "price_out": 10}}}, headers=admin).json()["connection"]["connection_id"]
    ok = c.put("/api/models/bindings/classifier", json={"connection_id": local, "model": "qwen2.5:3b"}, headers=admin)
    assert ok.status_code == 200 and ok.json()["binding"]["handling"] == "full", ok.text
    # a third party gets no content until the connection says so
    r = c.put("/api/models/bindings/compressor", json={"connection_id": hosted, "model": "gpt-4o"}, headers=admin)
    assert r.status_code == 422 and r.json()["error"] == "third_party_content_forbidden", r.text
    chk = c.post("/api/models/bindings/check", json={"role": "router", "connection_id": hosted, "model": "gpt-4o"}, headers=admin).json()
    assert chk["allow"] is True and chk["handling"] == "metadata_only"
    c.patch(f"/api/models/connections/{hosted}", json={"rev": 1, "content_allowed": "full"}, headers=admin)
    assert c.put("/api/models/bindings/compressor", json={"connection_id": hosted, "model": "gpt-4o", "spend_cap_usd_day": 1.0}, headers=admin).status_code == 200
    # fallback must pass the guard too
    r = c.put("/api/models/bindings/classifier", json={"connection_id": local, "model": "qwen2.5:3b", "fallback": {"connection_id": hosted, "model": "gpt-4o"}}, headers=admin)
    assert r.status_code == 200
    c.patch(f"/api/models/connections/{hosted}", json={"rev": 2, "content_allowed": "none"}, headers=admin)
    r = c.put("/api/models/bindings/classifier", json={"connection_id": local, "model": "qwen2.5:3b", "fallback": {"connection_id": hosted, "model": "gpt-4o"}}, headers=admin)
    assert r.status_code == 422 and r.json()["error"] == "fallback_third_party_content_forbidden"
    # in use: the connection cannot be deleted while bound
    assert c.delete(f"/api/models/connections/{local}", headers=admin).status_code == 409
    assert c.delete("/api/models/bindings/classifier", headers=admin).json()["deleted"] is True
    assert c.delete(f"/api/models/connections/{local}", headers=admin).status_code == 200


def test_bindings_view_shows_the_settings_in_force_and_says_stored_ones_are_not_followed(world, stub, monkeypatch):
    app, admin, _ = world
    monkeypatch.setenv("CC_EVAL_JUDGE_MODEL", "claude-sonnet-5-5")
    c = local_client(app)
    d = c.get("/api/models/bindings", headers=admin).json()
    judge = next(b for b in d["in_force"] if b["role"] == "judge")
    assert judge["model"] == "claude-sonnet-5-5" and judge["source"]["set"][0]["name"] == "CC_EVAL_JUDGE_MODEL" and "Stored bindings for the judge role are followed" in d["note"] and "still follow their settings" in d["note"]
    assert d["unmapped_roles"] == ["compressor", "router", "embedder", "shadow"]
    e = c.get("/api/models/roles/judge/explain", headers=admin).json()
    assert any("CC_EVAL_JUDGE_MODEL" in line for line in e["in_force"])
    conns = c.get("/api/models/connections", headers=admin).json()
    assert {x["connection_id"] for x in conns["from_settings"]} == {"settings:judge", "settings:clarity", "settings:upstream"}


def test_cost_and_slm_routes_compute_without_a_call(world):
    app, admin, _ = world
    c = local_client(app)
    r = c.post("/api/models/slm-worth-it", json={"samples": 100, "saved_tokens": 300, "latency_ms": 200, "cost_usd": 0, "quality_delta": 0.0}, headers=admin).json()
    assert r["verdict"] == "keep"
    r = c.post("/api/models/cost-estimate", json={"connection": {"name": "x", "provider": "openai", "credential": "env:CC_MODEL_SECRET_K"}, "model": "m", "requests_per_day": 5}, headers=admin).json()
    assert r["known"] is False and r["usd_per_day"] is None


def test_fallback_failopen_on_timeout():
    """The role runtime: a timeout falls back, then fails open to the deterministic path for a role that fails open; the Judge skips."""
    counted = []

    def boom(status):
        def f():
            raise ms.CallFailure(status)
        return f

    r = ms.run_with_fallback("compressor", boom("timeout"), lambda: "fallback text", count=counted.append)
    assert r == {"action": "use_fallback", "value": "fallback text", "reason": "timeout"} and counted == ["fallback"]
    counted.clear()
    r = ms.run_with_fallback("compressor", boom("timeout"), boom("error"), count=counted.append)
    assert r["action"] == "fail_open_deterministic" and r["value"] is None and counted == ["fail_open"]
    r = ms.run_with_fallback("classifier", lambda: (_ for _ in ()).throw(TimeoutError()), None, count=counted.append)
    assert r["action"] == "fail_open_deterministic" and r["reason"] == "timeout"
    assert ms.run_with_fallback("judge", boom("error"))["action"] == "skip"
    assert ms.run_with_fallback("upstream", boom("error"))["action"] == "error"
    assert ms.run_with_fallback("router", lambda: "ok")["action"] == "use_primary"
    # an unexpected exception in a model call is an error, never a crash of the request
    assert ms.run_with_fallback("compressor", lambda: 1 / 0)["action"] == "fail_open_deterministic"


def test_use_counters_are_kept_per_workspace_and_day(world):
    import psycopg
    app, _, _ = world
    with psycopg.connect(app.test_dsn) as conn:
        ms.bump_use(conn, "ws_default", "compressor", "mc_1", spent_usd=0.5, fallback=True)
        ms.bump_use(conn, "ws_default", "compressor", "mc_1", fail_open=True)
        rows = ms.use_today(conn, "ws_default")
        conn.commit()
    assert rows == [{"role": "compressor", "connection_id": "mc_1", "calls": 2, "spent_usd": 0.5, "fallbacks": 1, "fail_open": 1}]


def test_binding_scope_visibility(world):
    """A workspace sees its own rows, never another workspace's, and a system row is visible to all (scope ladder)."""
    import psycopg
    app, _, _ = world
    with psycopg.connect(app.test_dsn) as conn:
        for cid, ws in (("mc_a", "ws_default"), ("mc_b", "ws_other")):
            conn.execute("INSERT INTO cc_model_connections (connection_id, name, provider, data_class, scope_kind, scope_id, org_id, workspace_id) "
                         "VALUES (%s, %s, 'ollama', 'local', 'workspace', %s, '', %s)", (cid, cid, ws, ws))
        rows = ms.list_connections(conn, {"org_id": "", "workspace_id": "ws_default", "department_ids": [], "application_id": "", "agent": ""})
    assert [r["connection_id"] for r in rows] == ["mc_a"]
