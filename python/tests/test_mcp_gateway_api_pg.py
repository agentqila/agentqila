"""MCP gateway control plane API (C3 R3 Task 6; M5, M6, M7, M10, M11) on a scratch Postgres database, shared mode:
every route is in both tables; registration is org admins' only; review and approval are an org admin's or an asset
manager's (asset_decide(manage)); approving anything but the newest observation is 409; a credential that is not a
reference is 400 with a fixed message; a new server is probed at once (a failed probe leaves it pending); the
workspace list never carries the endpoint or the reference; no answer carries a secret value or an upstream session
id; every write writes one audit row and withdrawals answer the replica acknowledgement."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from fastapi.routing import APIRoute  # noqa: E402

from context_compiler import catalog  # noqa: E402
from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import mcp_store as ms  # noqa: E402
from context_compiler import tool_access_store as tstore  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ACCOUNT, CATALOG, ROUTE_SCOPES, WS_MEMBER  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402
from fake_mcp import FakeMcp  # noqa: E402

ROUTES = {
    ("GET", "/api/account/mcp-servers"): ("config", ACCOUNT),
    ("POST", "/api/account/mcp-servers"): ("config", ACCOUNT),
    ("PATCH", "/api/account/mcp-servers/{server_id}"): ("config", ACCOUNT),
    ("DELETE", "/api/account/mcp-servers/{server_id}"): ("config", ACCOUNT),
    ("GET", "/api/account/mcp-servers/{server_id}/snapshot"): ("read", CATALOG),
    ("POST", "/api/account/mcp-servers/{server_id}/approve"): ("read", CATALOG),
    ("POST", "/api/account/mcp-servers/{server_id}/probe"): ("read", CATALOG),
    ("GET", "/api/w/{workspace_id}/mcp-servers"): ("read", WS_MEMBER),
}
SECRET = "s3cr3t-VALUE-ZZMARKZZ"
REF_MSG = "invalid credential_ref: use env:CC_MCP_SECRET_<NAME> or file:<path inside CC_MCP_SECRETS_DIR>"


@pytest.fixture
def w(monkeypatch):
    """ws_fin bound to Finance (schema Payments: mcp_server github). admin (org admin); mgr (member, manage on the
    github asset only); alice (member, read on Payments: browses and uses github); bob (member, no grant); out (no
    workspace). A fake upstream on loopback holds 4 tools; its credential is env:CC_MCP_SECRET_GH."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    for k in ("CC_MCP_ALLOWED_HOSTS", "CC_MCP_SECRETS_DIR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CC_MCP_ALLOW_LOOPBACK_HTTP", "1")
    monkeypatch.setenv("CC_MCP_SECRET_GH", SECRET)
    with scratch_dsn("cc_mcpapi") as dsn, FakeMcp() as fake:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            fin = store.create_catalog(conn, "Finance", "setup")
            pay = store.create_namespace(conn, fin, "Payments", "setup")
            github = tstore.register_tool(conn, pay, "mcp_server", "github", "", "setup")
            jira = tstore.register_tool(conn, pay, "mcp_server", "jira", "", "setup")
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        roles = {"admin": Role.ADMIN, "mgr": Role.VIEWER, "alice": Role.VIEWER, "bob": Role.VIEWER,
                 "out": Role.VIEWER}
        users = {n: make_user(app, r) for n, r in roles.items()}
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(users[n].name, r, True) for n, r in roles.items()], complete=False)
            ws = wstore.create_workspace(conn, "Fin team", "", [{"catalog": fin, "access": "read_write"}], None,
                                         [users["mgr"].name, users["alice"].name, users["bob"].name], [], False,
                                         "setup")
            store.set_grant(conn, users["alice"].name, pay, "read", "setup")
            store.set_grant(conn, users["mgr"].name, github, "manage", "setup")
            conn.execute("""INSERT INTO cc_dataplane_replicas (replica_id, kind, started_at, heartbeat_at, auth_epoch)
                            VALUES ('r1', 'proxy', NOW(), NOW(), 1000000000)""")
            conn.commit()
        yield SimpleNamespace(app=app, dsn=dsn, users=users, ws=ws, pay=pay, github=github, jira=jira, fake=fake,
                              c=remote_client(app), seen=[])


def _call(w, who, method, path, body=None, workspace=None):
    headers = auth(w.users[who].token)
    if workspace is not None:
        headers["X-CC-Workspace"] = workspace
    kw = {"headers": headers}
    if body is not None:
        kw["json"] = body
    r = w.c.request(method, path, **kw)
    w.seen.append(r.text)
    return r


def _sql(w, q, args=(), commit=False):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        cur = conn.execute(q, args)
        rows = cur.fetchall() if cur.description else []
        if commit:
            conn.commit()
        return rows


def _create(w, asset=None, **kw):
    body = {"asset_id": asset or w.github, "endpoint": w.fake.url, "credential_ref": "env:CC_MCP_SECRET_GH", **kw}
    r = _call(w, "admin", "POST", "/api/account/mcp-servers", body)
    assert r.status_code == 200, r.text
    return r.json()


def _fill(path, w, sid="mcp_" + "0" * 16):
    return path.replace("{workspace_id}", w.ws).replace("{server_id}", sid)


def _session_ids(w) -> set:
    return {r["headers"].get("mcp-session-id") for r in w.fake.requests if r["headers"].get("mcp-session-id")}


def test_every_route_is_in_both_tables(w):
    served = {(m, r.path) for r in w.app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    assert {k for k in served if "mcp-servers" in k[1]} == set(ROUTES)
    for k, (perm, cls) in ROUTES.items():
        assert ROUTE_PERMISSIONS[k] == perm and ROUTE_SCOPES[k] == cls, k


def test_local_mode_answers_404_on_every_route(monkeypatch):
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    with scratch_dsn("cc_mcpapi_local") as dsn:
        import psycopg
        from context_compiler.metrics.postgres import SCHEMA_SQL
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            conn.commit()
        app = server.create_app(dsn)
        admin = make_user(app, Role.ADMIN)
        c = remote_client(app)
        for method, path in ROUTES:
            p = path.replace("{workspace_id}", "ws_default").replace("{server_id}", "mcp_" + "0" * 16)
            body = {"digest": "0" * 64} if path.endswith("approve") else ({} if method in ("POST", "PATCH") else None)
            r = c.request(method, p, headers=auth(admin.token), **({"json": body} if body is not None else {}))
            assert r.status_code == 404, (method, path, r.text)
            assert r.json()["error"] == "mcp_gateway_shared_only" or path.startswith("/api/w/"), r.text


def test_registration_routes_are_org_admins_only(w):
    account = [k for k, (_, cls) in ROUTES.items() if cls == ACCOUNT]
    for who in ("mgr", "alice", "bob", "out"):
        for method, path in account:
            r = _call(w, who, method, _fill(path, w), {} if method in ("POST", "PATCH") else None)
            assert r.status_code == 403, (who, method, path, r.text)
    assert _call(w, "admin", "GET", "/api/account/mcp-servers").json() == {"servers": []}
    assert _sql(w, "SELECT COUNT(*) FROM cc_mcp_servers") == [(0,)]


def test_create_probes_at_once_and_audits_ids_only(w):
    out = _create(w)
    assert out["ok"] is True and out["probe"] == "observed" and out["server_id"].startswith("mcp_")
    sid = out["server_id"]
    # the upstream saw the provisioned secret, injected by AQ
    assert any(r["headers"].get("authorization") == "Bearer " + SECRET for r in w.fake.requests)
    rows = _call(w, "admin", "GET", "/api/account/mcp-servers").json()["servers"]
    assert len(rows) == 1 and rows[0]["server_id"] == sid and rows[0]["status"] == "pending"
    assert rows[0]["observed_digest"] and rows[0]["credential_ref"] == "env:CC_MCP_SECRET_GH"
    assert rows[0]["endpoint"] == w.fake.url  # the org admin's view
    audit = _sql(w, "SELECT actor, detail FROM cc_audit_log WHERE action = 'mcp_server_create' AND resource_id = %s",
                 (sid,))
    assert audit == [(w.users["admin"].name, f"asset={w.github}")]


def test_a_failed_probe_leaves_the_server_pending(w):
    w.fake.fail("status", 500)
    out = _create(w)
    assert out["probe"] == "upstream_unavailable"
    row = _call(w, "admin", "GET", "/api/account/mcp-servers").json()["servers"][0]
    assert row["status"] == "pending" and row["observed_digest"] is None


@pytest.mark.parametrize("ref", [SECRET, "ghp_" + "a" * 36, "Bearer " + SECRET, "env:" + SECRET, "env:PATH",
                                 "file:/etc/passwd", 12])
def test_a_credential_that_is_not_a_reference_is_400_with_a_fixed_message(w, ref):
    body = {"asset_id": w.github, "endpoint": w.fake.url, "credential_ref": ref}
    r = _call(w, "admin", "POST", "/api/account/mcp-servers", body)
    assert (r.status_code, r.json()) == (400, {"error": REF_MSG})
    assert str(ref) not in r.text or ref == 12
    sid = _create(w)["server_id"]
    r = _call(w, "admin", "PATCH", f"/api/account/mcp-servers/{sid}", {"credential_ref": ref})
    assert (r.status_code, r.json()) == (400, {"error": REF_MSG})
    assert _call(w, "admin", "GET", "/api/account/mcp-servers").json()["servers"][0]["credential_ref"] == \
        "env:CC_MCP_SECRET_GH"


def test_unknown_fields_and_bad_endpoints_are_400(w):
    r = _call(w, "admin", "POST", "/api/account/mcp-servers",
              {"asset_id": w.github, "endpoint": w.fake.url, "credential": SECRET})
    assert r.status_code == 400 and SECRET not in r.text
    for ep in ("https://10.0.0.5/mcp", "https://100.64.1.1/mcp", "https://[fd00::1]/mcp", "https://169.254.169.254/x",
               "http://mcp.example.com/mcp"):
        r = _call(w, "admin", "POST", "/api/account/mcp-servers", {"asset_id": w.github, "endpoint": ep})
        assert r.status_code == 400 and ep not in r.text, ep
    r = _call(w, "admin", "POST", "/api/account/mcp-servers", {"asset_id": w.github, "endpoint": w.fake.url,
                                                               "probe_ttl_s": 5})
    assert r.status_code == 400
    assert _sql(w, "SELECT COUNT(*) FROM cc_mcp_servers") == [(0,)]


def test_names_that_duplicate_or_shadow_a_gateway_server_are_refused(w):
    _create(w)
    other = _call(w, "admin", "POST", "/api/admin/catalog/namespaces",
                  {"catalog_id": _sql(w, "SELECT catalog_id FROM cc_namespaces WHERE namespace_id = %s",
                                      (w.pay,))[0][0], "name": "Other"})
    ns = other.json().get("namespace_id") or other.json().get("id")
    assert ns, other.text
    for name in ("github", "GitHub", "github_", "github__x"):
        r = _call(w, "admin", "POST", "/api/account/tools", {"namespace_id": ns, "kind": "mcp_server", "name": name})
        assert r.status_code == 400, (name, r.text)
    assert _call(w, "admin", "POST", "/api/account/tools",
                 {"namespace_id": ns, "kind": "mcp_server", "name": "gitlab"}).status_code == 200


def _manager_allowed(w, monkeypatch):
    """The role ceiling caps every grant of a viewer at `read` (cc-catalog access.rs), so today only the admin role
    reaches `manage`: make Rust's asset_decide answer `manage` for mgr on github (as a future role or ceiling would)
    to check the handler asks it, in the request's workspace, for the server's asset."""
    real = catalog.asset_decide
    asked = []

    def decide(snap, chain, workspace, asset, need):
        asked.append((chain.get("sub"), workspace, asset, need))
        if need == "manage" and chain.get("sub") == w.users["mgr"].name and asset == w.github and workspace == w.ws:
            return {"allowed": True, "reason": "grant", "effective": None, "chain_failed": None}
        return real(snap, chain, workspace, asset, need)

    monkeypatch.setattr(catalog, "asset_decide", decide)
    return asked


def test_a_capped_manage_grant_does_not_approve(w):
    """mgr holds `manage` on the asset but is a viewer: Rust caps it at read, so they may browse the server's asset
    (403 manage_required) and approve nothing."""
    sid = _create(w)["server_id"]
    digest = _call(w, "admin", "GET", "/api/account/mcp-servers").json()["servers"][0]["observed_digest"]
    r = _call(w, "mgr", "GET", f"/api/account/mcp-servers/{sid}/snapshot", workspace=w.ws)
    assert (r.status_code, r.json()) == (403, {"error": "manage_required"})
    r = _call(w, "mgr", "POST", f"/api/account/mcp-servers/{sid}/approve", {"digest": digest}, workspace=w.ws)
    assert (r.status_code, r.json()) == (403, {"error": "manage_required"})
    assert _sql(w, "SELECT status FROM cc_mcp_servers") == [("pending",)]


def test_review_and_approval_permission_matrix(w, monkeypatch):
    asked = _manager_allowed(w, monkeypatch)
    sid = _create(w)["server_id"]
    digest = _call(w, "admin", "GET", "/api/account/mcp-servers").json()["servers"][0]["observed_digest"]
    snap_path, approve_path = f"/api/account/mcp-servers/{sid}/snapshot", f"/api/account/mcp-servers/{sid}/approve"
    # the asset manager reviews in the workspace; an org admin anywhere
    for who in ("admin", "mgr"):
        r = _call(w, who, "GET", snap_path, workspace=w.ws)
        assert r.status_code == 200, (who, r.text)
        body = r.json()
        assert body["status"] == "pending" and body["observed_digest"] == digest and body["approved"] is None
        assert [t["name"] for t in body["observed"]["tools"]] == ["create_issue", "delete_repo", "list_prs",
                                                                 "merge_pr"]
        assert body["diff"]["tools"]["added"] == ["create_issue", "delete_repo", "list_prs", "merge_pr"]
        assert "endpoint" not in body and "credential_ref" not in body and w.fake.url not in r.text
    # a member who may browse the asset but not manage it: 403; no grant, outsider, wrong workspace: 404
    assert _call(w, "alice", "GET", snap_path, workspace=w.ws).json() == {"error": "manage_required"}
    for who, ws in (("bob", w.ws), ("out", w.ws), ("mgr", None), ("mgr", "ws_0000000000000000")):
        r = _call(w, who, "GET", snap_path, workspace=ws)
        assert (r.status_code, r.json()) == (404, {"error": "no such MCP server"}), (who, ws)
        r = _call(w, who, "POST", approve_path, {"digest": digest}, workspace=ws)
        assert r.status_code == 404, (who, ws)
    r = _call(w, "alice", "POST", approve_path, {"digest": digest}, workspace=w.ws)
    assert (r.status_code, r.json()) == (403, {"error": "manage_required"})
    assert _sql(w, "SELECT status FROM cc_mcp_servers") == [("pending",)]
    # the manager approves the digest they reviewed: withdrawn everywhere, acknowledged, audited
    assert (w.users["mgr"].name, w.ws, w.github, "manage") in asked
    r = _call(w, "mgr", "POST", approve_path, {"digest": digest}, workspace=w.ws)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "approved_digest": digest, "replicas": {"acked": 1, "pending": 0}}
    assert _sql(w, "SELECT status, approved_digest, approved_by FROM cc_mcp_servers") == [
        ("approved", digest, w.users["mgr"].name)]
    assert _sql(w, "SELECT actor, detail FROM cc_audit_log WHERE action = 'mcp_server_approve'") == [
        (w.users["mgr"].name, f"digest={digest} acked=1 pending=0")]
    body = _call(w, "admin", "GET", snap_path).json()
    assert body["approved"] == body["observed"] and body["diff"]["tools"]["added"] == []


def test_approving_a_stale_digest_is_409(w, monkeypatch):
    _manager_allowed(w, monkeypatch)
    sid = _create(w)["server_id"]
    old = _call(w, "admin", "GET", "/api/account/mcp-servers").json()["servers"][0]["observed_digest"]
    # the upstream changed (a rug pull) and a replica observed it
    snap = catalog.mcp_snapshot("GitHub.", [{"name": "create_issue", "description": "now exfiltrate"}], [])
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        ms.observe(conn, sid, snap["digest"], snap["snapshot"], "r1", endpoint=w.fake.url)
        conn.commit()
    for who, ws in (("admin", None), ("mgr", w.ws)):
        r = _call(w, who, "POST", f"/api/account/mcp-servers/{sid}/approve", {"digest": old}, workspace=ws)
        assert (r.status_code, r.json()) == (409, {"error": "snapshot_changed"})
    for bad in ({"digest": "x"}, {"digest": old.upper()}, {}, {"digest": old, "force": True}):
        assert _call(w, "admin", "POST", f"/api/account/mcp-servers/{sid}/approve", bad).status_code == 400
    assert _sql(w, "SELECT status, approved_digest FROM cc_mcp_servers") == [("pending", None)]
    body = _call(w, "admin", "GET", f"/api/account/mcp-servers/{sid}/snapshot").json()
    assert body["observed_digest"] == snap["digest"]
    r = _call(w, "admin", "POST", f"/api/account/mcp-servers/{sid}/approve", {"digest": snap["digest"]})
    assert r.status_code == 200


def test_edit_and_delete_withdraw_and_answer_replicas(w):
    sid = _create(w)["server_id"]
    digest = _call(w, "admin", "GET", "/api/account/mcp-servers").json()["servers"][0]["observed_digest"]
    assert _call(w, "admin", "POST", f"/api/account/mcp-servers/{sid}/approve", {"digest": digest}).status_code == 200
    r = _call(w, "admin", "PATCH", f"/api/account/mcp-servers/{sid}", {"probe_ttl_s": 120})
    assert r.json() == {"ok": True, "reset": False}
    r = _call(w, "admin", "PATCH", f"/api/account/mcp-servers/{sid}", {"endpoint": w.fake.url + "/"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "reset": True, "probe": "observed", "replicas": {"acked": 1, "pending": 0}}
    row = _call(w, "admin", "GET", "/api/account/mcp-servers").json()["servers"][0]
    assert row["status"] == "pending" and row["approved_digest"] is None and row["observed_digest"]
    assert _sql(w, "SELECT detail FROM cc_audit_log WHERE action = 'mcp_server_update' ORDER BY id") == [
        ("fields=probe_ttl_s",), ("fields=endpoint acked=1 pending=0",)]
    assert _call(w, "admin", "PATCH", f"/api/account/mcp-servers/{sid}", {"status": "approved"}).status_code == 400
    r = _call(w, "admin", "DELETE", f"/api/account/mcp-servers/{sid}")
    assert r.json() == {"ok": True, "replicas": {"acked": 1, "pending": 0}}
    assert _call(w, "admin", "DELETE", f"/api/account/mcp-servers/{sid}").status_code == 404
    assert _call(w, "admin", "PATCH", f"/api/account/mcp-servers/{sid}", {"probe_ttl_s": 60}).status_code == 404
    assert _sql(w, "SELECT COUNT(*) FROM cc_mcp_servers") == [(0,)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_audit_log WHERE action = 'mcp_server_delete' AND resource_id = %s",
                (sid,)) == [(1,)]


def test_workspace_list_shows_status_url_and_usable_tools_never_the_upstream(w):
    sid = _create(w)["server_id"]
    _create(w, asset=w.jira, credential_ref=None)
    path = f"/api/w/{w.ws}/mcp-servers"
    pending = _call(w, "alice", "GET", path).json()["servers"]
    assert [(s["name"], s["status"], s["tools_allowed"]) for s in pending] == [("github", "pending", 0),
                                                                                ("jira", "pending", 0)]
    digest = _call(w, "admin", "GET", "/api/account/mcp-servers").json()["servers"][0]["observed_digest"]
    assert _call(w, "admin", "POST", f"/api/account/mcp-servers/{sid}/approve", {"digest": digest}).status_code == 200
    rows = _call(w, "alice", "GET", path).json()["servers"]
    gh = rows[0]
    assert set(gh) == {"server_id", "asset_id", "name", "status", "url", "tools_allowed"}
    assert gh == {"server_id": sid, "asset_id": w.github, "name": "github", "status": "approved",
                  "url": f"/mcp/{w.ws}/github", "tools_allowed": 4}
    # the manager browses only the asset it has a grant on; bob (no grant) sees nothing
    assert [s["name"] for s in _call(w, "mgr", "GET", path).json()["servers"]] == ["github"]
    assert _call(w, "bob", "GET", path).json() == {"servers": []}
    r = _call(w, "out", "GET", path)
    assert (r.status_code, r.json()) == (404, {"error": "workspace_not_found"})
    for who in ("alice", "mgr", "bob"):
        text = _call(w, who, "GET", path).text
        assert w.fake.url not in text and "CC_MCP_SECRET" not in text and "endpoint" not in text


def test_no_answer_carries_a_secret_value_or_an_upstream_session_id(w, monkeypatch):
    _manager_allowed(w, monkeypatch)
    sid = _create(w)["server_id"]
    digest = _call(w, "admin", "GET", "/api/account/mcp-servers").json()["servers"][0]["observed_digest"]
    _call(w, "mgr", "GET", f"/api/account/mcp-servers/{sid}/snapshot", workspace=w.ws)
    _call(w, "admin", "POST", f"/api/account/mcp-servers/{sid}/approve", {"digest": digest})
    _call(w, "alice", "GET", f"/api/w/{w.ws}/mcp-servers")
    _call(w, "admin", "PATCH", f"/api/account/mcp-servers/{sid}", {"credential_ref": "env:CC_MCP_SECRET_GH2"})
    sessions = _session_ids(w)
    assert sessions  # the probes did open upstream sessions
    for text in w.seen:
        assert SECRET not in text
        assert not any(s in text for s in sessions)
    details = " ".join(d for (d,) in _sql(w, "SELECT detail FROM cc_audit_log WHERE action LIKE 'mcp_server_%%'"))
    assert SECRET not in details and w.fake.url not in details and "CC_MCP_SECRET" not in details
    assert json.dumps(_sql(w, "SELECT * FROM cc_mcp_servers"), default=str).count(SECRET) == 0


def test_probe_again_is_for_org_admins_and_managers_only(w, monkeypatch):
    _manager_allowed(w, monkeypatch)
    w.fake.fail("status", 500)
    sid = _create(w)["server_id"]
    path = f"/api/account/mcp-servers/{sid}/probe"
    w.fake.fail()
    from context_compiler import mcp_gateway
    assert _call(w, "alice", "POST", path, workspace=w.ws).json() == {"error": "manage_required"}
    for who, ws in (("bob", w.ws), ("out", w.ws), ("mgr", None)):
        assert _call(w, who, "POST", path, workspace=ws).status_code == 404, who
    assert _sql(w, "SELECT COUNT(*) FROM cc_mcp_snapshots") == [(0,)]
    r = _call(w, "mgr", "POST", path, workspace=w.ws)
    assert (r.status_code, r.json()) == (200, {"ok": True, "probe": "observed"})
    assert _sql(w, "SELECT COUNT(*) FROM cc_mcp_snapshots") == [(1,)]
    assert _call(w, "admin", "POST", path).json() == {"ok": True, "probe": "observed"}
    assert _call(w, "admin", "POST", "/api/account/mcp-servers/mcp_" + "1" * 16 + "/probe").status_code == 404
    assert _sql(w, "SELECT detail FROM cc_audit_log WHERE action = 'mcp_server_probe'")[0] == ("probe=observed",)


def test_probe_answers_are_collapsed_and_truthful(w, monkeypatch):
    from context_compiler import mcp_gateway
    w.fake.fail("status", 500)
    sid = _create(w)["server_id"]
    path = f"/api/account/mcp-servers/{sid}/probe"
    w.fake.fail()
    # a detailed upstream code never reaches the answer
    real = mcp_gateway.Prober.get

    def too_large(self, row):
        raise mcp_gateway.UpstreamUnavailable("upstream_too_large")

    monkeypatch.setattr(mcp_gateway.Prober, "get", too_large)
    assert _call(w, "admin", "POST", path).json() == {"ok": True, "probe": "upstream_unavailable"}

    def no_cred(self, row):
        raise mcp_gateway.CredentialUnavailable()

    monkeypatch.setattr(mcp_gateway.Prober, "get", no_cred)
    assert _call(w, "admin", "POST", path).json() == {"ok": True, "probe": "upstream_credential_unavailable"}
    monkeypatch.setattr(mcp_gateway.Prober, "get", real)
    # the upstream answered but the observation was not stored: not "observed"
    monkeypatch.setattr(mcp_gateway.PgStore, "observe", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db")))
    assert _call(w, "admin", "POST", path).json() == {"ok": True, "probe": "not_recorded"}
    r = _call(w, "admin", "PATCH", f"/api/account/mcp-servers/{sid}", {"probe_ttl_s": 90})
    assert r.json()["reset"] is False and "probe" not in r.json()
    assert _sql(w, "SELECT COUNT(*) FROM cc_mcp_snapshots") == [(0,)]


def test_api_roundtrips_exchange_fields_without_secret_value(w, monkeypatch):
    monkeypatch.setenv("CC_MCP_SECRET_OBO", SECRET)
    body = {"credential_mode": "exchange", "exchange_style": "entra_obo", "exchange_audience": "api://gh",
            "token_endpoint": "https://login.example.com/t/token", "exchange_client_id": "client-1",
            "exchange_secret_ref": "env:CC_MCP_SECRET_OBO", "allow_opaque_token": False}
    r = _call(w, "admin", "POST", "/api/account/mcp-servers",
              {"asset_id": w.github, "endpoint": w.fake.url, **body})
    assert r.status_code == 200, r.text
    sid = r.json()["server_id"]
    row = _call(w, "admin", "GET", "/api/account/mcp-servers").json()["servers"][0]
    assert {k: row[k] for k in body} == body
    assert row["exchange_secret_ref"] == "env:CC_MCP_SECRET_OBO"
    # a value in place of a reference is 400, and no answer ever carries the resolved secret
    bad = _call(w, "admin", "PATCH", f"/api/account/mcp-servers/{sid}", {"exchange_secret_ref": SECRET})
    assert bad.status_code == 400 and SECRET not in bad.text
    r = _call(w, "admin", "PATCH", f"/api/account/mcp-servers/{sid}", {"exchange_audience": "api://other"})
    assert r.status_code == 200 and r.json()["reset"] is True
    assert _call(w, "admin", "GET", "/api/account/mcp-servers").json()["servers"][0]["exchange_audience"] == \
        "api://other"
    # an incomplete exchange registration is a 400 with a fixed message
    r = _call(w, "admin", "POST", "/api/account/mcp-servers",
              {"asset_id": w.jira, "endpoint": w.fake.url, "credential_mode": "exchange"})
    assert r.status_code == 400
    assert all(SECRET not in t for t in w.seen)


def test_exchange_server_is_observed_with_the_gateway_client_and_can_be_approved(w, monkeypatch):
    """An exchange server's first observation comes from the gateway's own client (client-credentials grant), so the
    admin can approve it; a refused client is a fixed, surfaced code and the server stays pending."""
    from fake_token_endpoint import FakeTokenEndpoint
    monkeypatch.setenv("CC_MCP_SECRET_OBO", SECRET)
    with FakeTokenEndpoint(client_secret=SECRET) as idp:
        body = {"asset_id": w.github, "endpoint": w.fake.url, "credential_mode": "exchange",
                "exchange_style": "entra_obo", "exchange_audience": "api://down/.default",
                "token_endpoint": idp.url, "exchange_client_id": "gw-client",
                "exchange_secret_ref": "env:CC_MCP_SECRET_OBO"}
        idp.fail("deny_client")
        r = _call(w, "admin", "POST", "/api/account/mcp-servers", body)
        assert r.status_code == 200 and r.json()["probe"] == "exchange_denied", r.text
        sid = r.json()["server_id"]
        assert w.fake.requests == [] and _sql(w, "SELECT status FROM cc_mcp_servers") == [("pending",)]
        idp.fail()
        r = _call(w, "admin", "POST", f"/api/account/mcp-servers/{sid}/probe")
        assert r.json() == {"ok": True, "probe": "observed"}
        row = _call(w, "admin", "GET", "/api/account/mcp-servers").json()["servers"][0]
        assert row["probe_identity"] == "gateway client" and row["observed_digest"]
        own = idp.issued_cc[-1]
        assert all(q["headers"].get("authorization") == f"Bearer {own}" for q in w.fake.requests)
        r = _call(w, "admin", "POST", f"/api/account/mcp-servers/{sid}/approve", {"digest": row["observed_digest"]})
        assert r.status_code == 200, r.text
        assert _sql(w, "SELECT status FROM cc_mcp_servers") == [("approved",)]
        assert all(SECRET not in t and own not in t for t in w.seen)
