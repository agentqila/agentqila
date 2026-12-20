"""Connector routes through the real app (local mode, scratch Postgres, stub vendor) and the scope/RLS leakage of the three
connector tables under the fail-closed `cc_tenant` role. Needs CC_TEST_POSTGRES_DSN (a database named cc_test_* / cc_int_*
is created and dropped; never ccdb)."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from fastapi.routing import APIRoute  # noqa: E402

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import integrations_api, rls  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ORG, ROUTE_SCOPES  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402

SECRET_URL = "https://hooks.slack.com/services/T000/B000/ZZZZSECRETZZZZ"


class Vendor:
    def __init__(self):
        self.got, self.status = [], 200
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                outer.got.append(json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}"))
                self.send_response(outer.status)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/h"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


@pytest.fixture
def world(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    monkeypatch.delenv("CC_CONNECTORS", raising=False)
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    vendor = Vendor()
    with scratch_dsn("cc_int_api") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            store.apply_r2_migration(conn, [("root", "admin", True)])
            conn.commit()
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": True, "recording": {"store_content": True, "debug_log": False}})
        app = server.create_app(dsn)
        admin, viewer = make_user(app, Role.ADMIN), make_user(app, Role.VIEWER)
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(admin.name, Role.ADMIN, True), (viewer.name, Role.VIEWER, True)], complete=False)
            wstore.set_member(conn, "ws_default", admin.name, "admin", "setup")
            wstore.set_member(conn, "ws_default", viewer.name, "user", "setup")
            conn.commit()
        yield app, auth(admin.token), auth(viewer.token), vendor, dsn
    vendor.srv.shutdown()
    vendor.srv.server_close()


def test_every_route_is_registered_admin_gated_and_org_scoped(world):
    app = world[0]
    served = {(m, r.path) for r in app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    for key in integrations_api.ROUTES:
        assert key in served, key
        assert ROUTE_PERMISSIONS[key] == "config" and ROUTE_SCOPES[key] == ORG, key


def test_flag_off_answers_404_everywhere(world, monkeypatch):
    app, admin, _, _, _ = world
    monkeypatch.setenv("CC_CONNECTORS", "off")
    c = local_client(app)
    for method, path in (("GET", "/api/connectors/schema"), ("GET", "/api/connectors"), ("POST", "/api/connectors"), ("GET", "/api/connectors/x")):
        r = c.request(method, path, json={} if method == "POST" else None, headers=admin)
        assert r.status_code == 404 and r.json()["error"] == "connectors_disabled", (method, path)


def test_shared_mode_default_is_off(world, monkeypatch):
    app, admin, _, _, _ = world
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    assert local_client(app).get("/api/connectors/schema", headers=admin).status_code in (403, 404)


def test_a_viewer_cannot_read_or_change(world):
    app, admin, viewer, _, _ = world
    c = local_client(app)
    for method, path in (("GET", "/api/connectors/schema"), ("GET", "/api/connectors"), ("POST", "/api/connectors")):
        assert c.request(method, path, json={} if method == "POST" else None, headers=viewer).status_code == 403, (method, path)


def test_schema_is_the_rust_schema(world):
    app, admin, _, _, _ = world
    s = local_client(app).get("/api/connectors/schema", headers=admin).json()
    assert s["contract"] == 1 and s["reference_schemes"] == ["env", "file"]
    assert next(k for k in s["kinds"] if k["id"] == "alert_webhook")["fields"][1]["options"] == ["json", "slack", "teams"]


def test_lifecycle_with_audit_stub_vendor_and_health(world, monkeypatch):
    app, admin, _, vendor, dsn = world
    monkeypatch.setenv("E4_HOOK_URL", vendor.url)
    c = local_client(app)
    r = c.post("/api/connectors", json={"kind": "alert_slack", "name": "ops", "scope": "org", "config": {"webhook_url": "env:E4_HOOK_URL"}}, headers=admin)
    assert r.status_code == 200, r.text
    cn = r.json()["connector"]
    cid = cn["connector_id"]
    assert cn["enabled"] is False and cn["health"]["state"] == "disabled" and cn["config"] == {"webhook_url": "env:E4_HOOK_URL"}
    # nothing exists until configured: a second list shows exactly this one
    assert [x["connector_id"] for x in c.get("/api/connectors", headers=admin).json()["connectors"]] == [cid]
    # update is optimistic and reports names only
    r = c.patch(f"/api/connectors/{cid}", json={"rev": 99, "name": "ops2"}, headers=admin)
    assert r.status_code == 409
    r = c.patch(f"/api/connectors/{cid}", json={"rev": cn["rev"], "name": "ops2"}, headers=admin)
    assert r.status_code == 200 and r.json()["changed"] == ["name"]
    # enable, test against the stub vendor
    assert c.post(f"/api/connectors/{cid}/enable", json={}, headers=admin).json()["connector"]["enabled"] is True
    r = c.post(f"/api/connectors/{cid}/test", json={}, headers=admin)
    assert r.status_code == 200 and r.json()["result"]["ok"] is True and set(r.json()["result"]) == {"ok", "latency_bucket", "error_class"}
    assert len(vendor.got) == 1
    h = c.get(f"/api/connectors/{cid}", headers=admin).json()["connector"]["health"]
    assert h["state"] == "healthy" and h["delivered"] == 1
    vendor.status = 500
    assert c.post(f"/api/connectors/{cid}/test", json={}, headers=admin).json()["result"]["error_class"] == "server_error"
    assert c.get(f"/api/connectors/{cid}", headers=admin).json()["connector"]["health"]["state"] == "failing"
    assert c.get(f"/api/connectors/{cid}/dead-letters", headers=admin).json() == {"dead_letters": []}
    assert c.post(f"/api/connectors/{cid}/disable", json={}, headers=admin).json()["connector"]["enabled"] is False
    assert c.delete(f"/api/connectors/{cid}", headers=admin).json() == {"deleted": True}
    assert c.get(f"/api/connectors/{cid}", headers=admin).status_code == 404
    # every attempt (the refused stale update too: audit comes first) wrote a row with Rust's action id and no values
    import psycopg
    with psycopg.connect(dsn) as conn:
        rows = conn.execute("SELECT action, detail FROM cc_audit_log WHERE action LIKE 'connector.%' ORDER BY id").fetchall()
    actions = [a for a, _ in rows]
    assert actions == ["connector.create", "connector.update", "connector.update", "connector.enable", "connector.test", "connector.test", "connector.disable", "connector.delete"], actions
    assert all("E4_HOOK_URL" not in d and vendor.url not in d for _, d in rows)


def test_a_secret_value_is_refused_and_never_stored_or_echoed(world):
    app, admin, _, _, dsn = world
    c = local_client(app)
    r = c.post("/api/connectors", json={"kind": "alert_slack", "name": "bad", "scope": "org", "config": {"webhook_url": SECRET_URL}}, headers=admin)
    assert r.status_code == 422 and r.json()["errors"][0]["code"] == "secret_value" and "ZZZZSECRETZZZZ" not in r.text
    r = c.post("/api/connectors", json={"kind": "alert_webhook", "name": "bad2", "scope": "org",
                                        "config": {"url": "https://example.com/x", "headers": {"Authorization": "Bearer abc"}}}, headers=admin)
    assert r.status_code == 422 and "Bearer" not in r.text
    r = c.post("/api/connectors", json={"kind": "alert_webhook", "name": "ssrf", "scope": "org", "config": {"url": "http://169.254.169.254/x"}}, headers=admin)
    assert r.status_code == 422 and r.json()["errors"][0]["code"] == "egress_refused"
    r = c.post("/api/connectors", json={"kind": "alert_webhook", "name": "fc", "scope": "org", "failure_mode": "fail_closed", "config": {"url": "http://127.0.0.1:9/x"}}, headers=admin)
    assert r.status_code == 422 and r.json()["errors"][0]["code"] == "fail_closed_not_allowed"
    import psycopg
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cc_integration_connectors").fetchone()[0] == 0
        assert "ZZZZSECRETZZZZ" not in json.dumps(conn.execute("SELECT detail FROM cc_audit_log").fetchall())


def test_a_failed_audit_write_means_nothing_is_applied(world, monkeypatch):
    app, admin, _, _, dsn = world
    db = app.state.database()

    def boom(*a, **k):
        raise RuntimeError("audit down")
    monkeypatch.setattr(db, "log_audit", boom)
    r = local_client(app).post("/api/connectors", json={"kind": "alert_webhook", "name": "x", "scope": "org", "config": {"url": "http://127.0.0.1:9/x"}}, headers=admin)
    assert r.status_code == 503
    import psycopg
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cc_integration_connectors").fetchone()[0] == 0


def test_workspace_scope_needs_a_real_workspace(world):
    app, admin, _, _, _ = world
    c = local_client(app)
    cfg = {"url": "http://127.0.0.1:9/x"}
    assert c.post("/api/connectors", json={"kind": "alert_webhook", "name": "w", "scope": "workspace", "workspace_id": "ws_nope", "config": cfg}, headers=admin).status_code == 422
    assert c.post("/api/connectors", json={"kind": "alert_webhook", "name": "w", "scope": "workspace", "workspace_id": "ws_default", "config": cfg}, headers=admin).status_code == 200
    # the OTLP exporter is org-scoped only
    r = c.post("/api/connectors", json={"kind": "otlp_export", "name": "o", "scope": "workspace", "workspace_id": "ws_default", "config": {"endpoint": "http://127.0.0.1:4318"}}, headers=admin)
    assert r.status_code == 422 and r.json()["errors"][0]["code"] == "scope_not_allowed"


# ---- scope / RLS leakage on the scope ladder ---------------------------------------------------------------------------

def test_connector_tables_do_not_leak_across_workspaces_or_orgs():
    import psycopg
    from context_compiler import attachments_store, runs, runs_turn_repair, tool_decisions_store, trace
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_int_rls") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        c.execute(SCHEMA_SQL)
        with c.transaction():
            c.execute(runs.RUN_TABLES_SQL)
        store.ensure_schema(c)
        c.execute(trace.TRACE_TABLE_DDL)
        c.execute(attachments_store.ATTACHMENTS_DDL)
        c.execute(tool_decisions_store.TOOL_DECISIONS_DDL)
        c.execute(runs_turn_repair._CREATE)
        c.execute(runs_turn_repair._CREATE_META)
        rls.ensure_schema(c)
        rls.ensure_roles(c)
        for org, wss in (("org_1", ("ws_a", "ws_b")), ("org_2", ("ws_c",))):
            c.execute("INSERT INTO cc_organizations (org_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", (org, org))
            for ws in wss:
                c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING", (ws, org, ws))

        def put(cid, org, ws):
            kind = "workspace" if ws else "org"
            sid = ws or org
            c.execute("INSERT INTO cc_integration_connectors (connector_id, kind, name, scope_kind, scope_id, org_id, workspace_id) "
                      "VALUES (%s,'alert_webhook',%s,%s,%s,%s,%s)", (cid, cid, kind, sid, org, ws))
            c.execute("INSERT INTO cc_integration_state (connector_id, scope_kind, scope_id, org_id, workspace_id) VALUES (%s,%s,%s,%s,%s)", (cid, kind, sid, org, ws))
            c.execute("INSERT INTO cc_integration_dead_letters (connector_id, scope_kind, scope_id, org_id, workspace_id, event_id, event_class, error_class, reason) "
                      "VALUES (%s,%s,%s,%s,%s,'e1','alert','timeout','attempts_exhausted')", (cid, kind, sid, org, ws))
        put("c_org1", "org_1", None)
        put("c_a", "org_1", "ws_a")
        put("c_b", "org_1", "ws_b")
        put("c_org2", "org_2", None)
        put("c_c", "org_2", "ws_c")

        import contextlib

        @contextlib.contextmanager
        def tenant(ws_ids, org_ids):
            with psycopg.connect(dsn) as t:
                t.execute("SELECT set_config('app.workspace_ids', %s, false), set_config('app.org_ids', %s, false)", (ws_ids, org_ids))
                t.execute(f"SET ROLE {rls.TENANT_ROLE}")
                try:
                    yield t
                finally:
                    t.rollback()

        def seen(table, ws_ids, org_ids):
            with tenant(ws_ids, org_ids) as t:
                return {r[0] for r in t.execute(f"SELECT connector_id FROM {table}").fetchall()}
        for table in ("cc_integration_connectors", "cc_integration_state", "cc_integration_dead_letters"):
            assert seen(table, "ws_a", "org_1") == {"c_org1", "c_a"}, table  # its own workspace and its org's, never ws_b, never org_2
            assert seen(table, "ws_c", "org_2") == {"c_org2", "c_c"}, table
            assert seen(table, "", "") == set(), table  # no scope: nothing
        with tenant("ws_a", "org_1") as t:
            # a write for another workspace is refused, and another workspace's row cannot be changed or deleted
            with pytest.raises(psycopg.errors.Error), t.transaction():
                t.execute("INSERT INTO cc_integration_connectors (connector_id, kind, name, scope_kind, scope_id, org_id, workspace_id) "
                          "VALUES ('c_x','alert_webhook','x','workspace','ws_b','org_1','ws_b')")
            assert t.execute("UPDATE cc_integration_connectors SET name='hijack' WHERE connector_id='c_b'").rowcount == 0
            assert t.execute("DELETE FROM cc_integration_connectors WHERE connector_id='c_b'").rowcount == 0
