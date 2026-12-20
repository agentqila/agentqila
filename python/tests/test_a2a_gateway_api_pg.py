"""A2A gateway control plane API (C3 R4 Task 10; AG5, AG11, AG13-AG16) on a scratch Postgres database, shared mode:
every route is in both tables; registration and caller credentials are org admins' only; the card review and
approval are an org admin's or an asset manager's (asset_decide(manage)); approving anything but the newest
observation is 409; a credential that is not a reference is 400 with a fixed message; a new agent is probed at once
(a failed probe leaves it pending); the workspace list never carries the card URL, the upstream endpoint or the
reference; a manager's card review hides the upstream address; no answer carries a secret value, a ticket or a push
token; every write writes one audit row and withdrawals answer the replica acknowledgement."""
from __future__ import annotations

import json
import secrets
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from fastapi.routing import APIRoute  # noqa: E402

from context_compiler import a2a_core  # noqa: E402
from context_compiler import a2a_store as a2s  # noqa: E402
from context_compiler import catalog  # noqa: E402
from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.a2a_gateway_api import HIDDEN  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ACCOUNT, CATALOG, ROUTE_SCOPES, WS_MEMBER  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402
from fake_a2a import FakeA2A  # noqa: E402

ROUTES = {
    ("GET", "/api/account/a2a-agents"): ("config", ACCOUNT),
    ("POST", "/api/account/a2a-agents"): ("config", ACCOUNT),
    ("PATCH", "/api/account/a2a-agents/{agent_id}"): ("config", ACCOUNT),
    ("DELETE", "/api/account/a2a-agents/{agent_id}"): ("config", ACCOUNT),
    ("POST", "/api/account/a2a-agents/{agent_id}/caller"): ("config", ACCOUNT),
    ("GET", "/api/account/a2a-agents/{agent_id}/card"): ("read", CATALOG),
    ("POST", "/api/account/a2a-agents/{agent_id}/approve"): ("read", CATALOG),
    ("POST", "/api/account/a2a-agents/{agent_id}/probe"): ("read", CATALOG),
    ("GET", "/api/w/{workspace_id}/agents"): ("read", WS_MEMBER),
}
SECRET = "s3cr3t-VALUE-ZZMARKZZ"
REF = "env:CC_A2A_SECRET_TOK"
REF_MSG = "invalid credential_ref: use env:CC_A2A_SECRET_<NAME> or file:<path inside CC_A2A_SECRETS_DIR>"
NO_AGENT = "a2a_" + "0" * 16


@pytest.fixture
def w(monkeypatch):
    """ws_fin bound to Finance (schema Payments: agent assets planner and helper). admin (org admin); mgr (member,
    manage on planner only); alice (member, read on Payments: browses and may call); bob (member, no grant); out (no
    workspace). A fake A2A agent on loopback requires its credential env:CC_A2A_SECRET_TOK."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    for k in ("CC_A2A_ALLOWED_HOSTS", "CC_A2A_SECRETS_DIR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CC_A2A_ALLOW_LOOPBACK_HTTP", "1")
    monkeypatch.setenv("CC_A2A_SECRET_TOK", SECRET)
    with scratch_dsn("cc_a2aapi") as dsn, FakeA2A("echo", token=SECRET) as fake:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            fin = store.create_catalog(conn, "Finance", "setup")
            pay = store.create_namespace(conn, fin, "Payments", "setup")
            planner = store.add_asset(conn, pay, "agent", "planner", "", "setup")
            helper = store.add_asset(conn, pay, "agent", "helper", "", "setup")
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
            store.set_grant(conn, users["mgr"].name, planner, "manage", "setup")
            conn.execute("""INSERT INTO cc_dataplane_replicas (replica_id, kind, started_at, heartbeat_at, auth_epoch)
                            VALUES ('r1', 'proxy', NOW(), NOW(), 1000000000)""")
            conn.commit()
        yield SimpleNamespace(app=app, dsn=dsn, users=users, ws=ws, pay=pay, planner=planner, helper=helper,
                              fake=fake, c=remote_client(app), seen=[])


def _call(w, who, method, path, body=None, workspace=None):
    headers = auth(w.users[who].token)
    if workspace is not None:
        headers["X-CC-Workspace"] = workspace
    kw = {"headers": headers}
    if body is not None:
        kw["json"] = body
    r = w.c.request(method, path, **kw)
    w.seen.append((who, r.text))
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
    body = {"asset_id": asset or w.planner, "card_url": w.fake.card_url, "credential_ref": REF, **kw}
    r = _call(w, "admin", "POST", "/api/account/a2a-agents", body)
    assert r.status_code == 200, r.text
    return r.json()


def _rows(w):
    return _call(w, "admin", "GET", "/api/account/a2a-agents").json()["agents"]


def _fill(path, w, aid=NO_AGENT):
    return path.replace("{workspace_id}", w.ws).replace("{agent_id}", aid)


def _manager_allowed(w, monkeypatch):
    """The role ceiling caps a viewer's grants at `read` (cc-catalog access.rs), so only the admin role reaches
    `manage` today: make Rust's asset_decide answer `manage` for mgr on planner (as a future role or ceiling would)
    to check the handler asks it, in the request's workspace, for the agent's asset."""
    real = catalog.asset_decide
    asked = []

    def decide(snap, chain, workspace, asset, need):
        asked.append((chain.get("sub"), workspace, asset, need))
        if need == "manage" and chain.get("sub") == w.users["mgr"].name and asset == w.planner and workspace == w.ws:
            return {"allowed": True, "reason": "grant", "effective": None, "chain_failed": None}
        return real(snap, chain, workspace, asset, need)

    monkeypatch.setattr(catalog, "asset_decide", decide)
    return asked


def test_every_route_is_in_both_tables(w):
    served = {(m, r.path) for r in w.app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    ours = {k for k in served if "a2a-agents" in k[1] or k[1] == "/api/w/{workspace_id}/agents"}
    assert ours == set(ROUTES)
    for k, (perm, cls) in ROUTES.items():
        assert ROUTE_PERMISSIONS[k] == perm and ROUTE_SCOPES[k] == cls, k


def test_local_mode_answers_404_on_every_route(monkeypatch):
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    with scratch_dsn("cc_a2aapi_local") as dsn:
        import psycopg
        from context_compiler.metrics.postgres import SCHEMA_SQL
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            conn.commit()
        app = server.create_app(dsn)
        admin = make_user(app, Role.ADMIN)
        c = remote_client(app)
        for method, path in ROUTES:
            p = path.replace("{workspace_id}", "ws_default").replace("{agent_id}", NO_AGENT)
            body = {"digest": "0" * 64} if path.endswith("approve") else ({} if method in ("POST", "PATCH") else None)
            r = c.request(method, p, headers=auth(admin.token), **({"json": body} if body is not None else {}))
            assert r.status_code == 404, (method, path, r.text)
            assert r.json()["error"] == "a2a_gateway_shared_only" or path.startswith("/api/w/"), r.text


def test_registration_and_caller_routes_are_org_admins_only(w):
    account = [k for k, (_, cls) in ROUTES.items() if cls == ACCOUNT]
    for who in ("mgr", "alice", "bob", "out"):
        for method, path in account:
            r = _call(w, who, method, _fill(path, w), {} if method in ("POST", "PATCH") else None)
            assert r.status_code == 403, (who, method, path, r.text)
    listed = _call(w, "admin", "GET", "/api/account/a2a-agents").json()
    assert listed["agents"] == []
    assert [(a["name"], a["registered"], w.ws in [x["id"] for x in a["workspaces"]]) for a in listed["assets"]] == [
        ("helper", False, True), ("planner", False, True)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_a2a_agents") == [(0,)]


def test_create_probes_at_once_and_audits_ids_only(w):
    out = _create(w)
    assert out["ok"] is True and out["probe"] == "observed" and out["agent_id"].startswith("a2a_")
    aid = out["agent_id"]
    # the upstream saw the provisioned secret, injected by AQ
    assert any(r["headers"].get("authorization") == "Bearer " + SECRET for r in w.fake.requests)
    rows = _rows(w)
    assert len(rows) == 1 and rows[0]["agent_id"] == aid and rows[0]["status"] == "pending"
    assert rows[0]["observed_digest"] and rows[0]["credential_ref"] == REF
    assert rows[0]["card_url"] == w.fake.card_url  # the org admin's view
    assert rows[0]["caller"] == {"enabled": False, "credentials": 0}
    assets = _call(w, "admin", "GET", "/api/account/a2a-agents").json()["assets"]
    assert [(a["name"], a["registered"]) for a in assets] == [("helper", False), ("planner", True)]
    audit = _sql(w, "SELECT actor, detail FROM cc_audit_log WHERE action = 'a2a_agent_create' AND resource_id = %s",
                 (aid,))
    assert audit == [(w.users["admin"].name, f"asset={w.planner}")]


def test_a_failed_probe_leaves_the_agent_pending(w):
    w.fake.raw_card = "not json"
    out = _create(w)
    assert out["probe"] == "agent_unavailable"
    row = _rows(w)[0]
    assert row["status"] == "pending" and row["observed_digest"] is None


def test_an_unreadable_credential_is_its_own_probe_answer(w, monkeypatch):
    monkeypatch.delenv("CC_A2A_SECRET_TOK")
    assert _create(w)["probe"] == "upstream_credential_unavailable"


@pytest.mark.parametrize("ref", [SECRET, "ghp_" + "a" * 36, "Bearer " + SECRET, "env:" + SECRET, "env:PATH",
                                 "env:CC_MCP_SECRET_TOK", "file:/etc/passwd", 12])
def test_a_credential_that_is_not_a_reference_is_400_with_a_fixed_message(w, ref):
    body = {"asset_id": w.planner, "card_url": w.fake.card_url, "credential_ref": ref}
    r = _call(w, "admin", "POST", "/api/account/a2a-agents", body)
    assert (r.status_code, r.json()) == (400, {"error": REF_MSG})
    assert str(ref) not in r.text or ref == 12
    aid = _create(w)["agent_id"]
    r = _call(w, "admin", "PATCH", f"/api/account/a2a-agents/{aid}", {"credential_ref": ref})
    assert (r.status_code, r.json()) == (400, {"error": REF_MSG})
    assert _rows(w)[0]["credential_ref"] == REF


def test_unknown_fields_bad_urls_and_reserved_modes_are_400(w):
    r = _call(w, "admin", "POST", "/api/account/a2a-agents",
              {"asset_id": w.planner, "card_url": w.fake.card_url, "credential": SECRET})
    assert r.status_code == 400 and SECRET not in r.text
    for url in ("https://10.0.0.5/.well-known/agent-card.json", "https://169.254.169.254/.well-known/agent-card.json",
                "http://agent.example.com/.well-known/agent-card.json", "https://agent.example.com/card.json",
                "https://u:p@agent.example.com/.well-known/agent-card.json"):
        r = _call(w, "admin", "POST", "/api/account/a2a-agents", {"asset_id": w.planner, "card_url": url})
        assert r.status_code == 400 and url not in r.text, url
    for extra in ({"probe_ttl_s": 5}, {"max_depth": 9}, {"upstream_auth": "obo"}, {"forward_identity": "token"}):
        r = _call(w, "admin", "POST", "/api/account/a2a-agents",
                  {"asset_id": w.planner, "card_url": w.fake.card_url, **extra})
        assert r.status_code == 400, extra
    assert _call(w, "admin", "POST", "/api/account/a2a-agents",
                 {"asset_id": w.planner, "card_url": w.fake.card_url, "upstream_auth": "obo"}).json() == {
        "error": "not_available"}
    assert _sql(w, "SELECT COUNT(*) FROM cc_a2a_agents") == [(0,)]


def test_a_capped_manage_grant_does_not_approve(w):
    """mgr holds `manage` on the asset but is a viewer: Rust caps it at read, so they may browse the agent's asset
    (403 manage_required) and approve nothing."""
    aid = _create(w)["agent_id"]
    digest = _rows(w)[0]["observed_digest"]
    r = _call(w, "mgr", "GET", f"/api/account/a2a-agents/{aid}/card", workspace=w.ws)
    assert (r.status_code, r.json()) == (403, {"error": "manage_required"})
    r = _call(w, "mgr", "POST", f"/api/account/a2a-agents/{aid}/approve", {"digest": digest}, workspace=w.ws)
    assert (r.status_code, r.json()) == (403, {"error": "manage_required"})
    assert _sql(w, "SELECT status FROM cc_a2a_agents") == [("pending",)]


def test_review_and_approval_permission_matrix(w, monkeypatch):
    asked = _manager_allowed(w, monkeypatch)
    aid = _create(w)["agent_id"]
    digest = _rows(w)[0]["observed_digest"]
    card_path, approve_path = f"/api/account/a2a-agents/{aid}/card", f"/api/account/a2a-agents/{aid}/approve"
    # the asset manager reviews in the workspace; an org admin anywhere
    for who in ("admin", "mgr"):
        r = _call(w, who, "GET", card_path, workspace=w.ws)
        assert r.status_code == 200, (who, r.text)
        body = r.json()
        assert body["status"] == "pending" and body["observed_digest"] == digest and body["approved"] is None
        assert [s["id"] for s in body["observed"]["skills"]] == ["echo"]
        assert body["diff"]["changed"] is True and body["diff"]["skills"]["added"] == ["echo"]
        assert body["signed"] is False and "card_url" not in body and "credential_ref" not in body
    # the org admin sees the upstream interface; the manager does not (AG15 "the full new card", minus the address)
    admin_card = _call(w, "admin", "GET", card_path).json()["observed"]
    assert admin_card["supportedInterfaces"][0]["url"] == w.fake.endpoint
    r = _call(w, "mgr", "GET", card_path, workspace=w.ws)
    assert r.json()["observed"]["supportedInterfaces"][0]["url"] == HIDDEN
    assert w.fake.base not in r.text and "127.0.0.1" not in r.text
    # a member who may browse the asset but not manage it: 403; no grant, outsider, wrong workspace: 404
    assert _call(w, "alice", "GET", card_path, workspace=w.ws).json() == {"error": "manage_required"}
    for who, ws in (("bob", w.ws), ("out", w.ws), ("mgr", None), ("mgr", "ws_0000000000000000")):
        r = _call(w, who, "GET", card_path, workspace=ws)
        assert (r.status_code, r.json()) == (404, {"error": "no such A2A agent"}), (who, ws)
        r = _call(w, who, "POST", approve_path, {"digest": digest}, workspace=ws)
        assert r.status_code == 404, (who, ws)
    r = _call(w, "alice", "POST", approve_path, {"digest": digest}, workspace=w.ws)
    assert (r.status_code, r.json()) == (403, {"error": "manage_required"})
    assert _sql(w, "SELECT status FROM cc_a2a_agents") == [("pending",)]
    # the manager approves the digest they reviewed: withdrawn everywhere, acknowledged, audited
    assert (w.users["mgr"].name, w.ws, w.planner, "manage") in asked
    r = _call(w, "mgr", "POST", approve_path, {"digest": digest}, workspace=w.ws)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "approved_digest": digest, "replicas": {"acked": 1, "pending": 0}}
    assert _sql(w, "SELECT status, approved_digest, approved_by FROM cc_a2a_agents") == [
        ("approved", digest, w.users["mgr"].name)]
    assert _sql(w, "SELECT actor, detail FROM cc_audit_log WHERE action = 'a2a_agent_approve'") == [
        (w.users["mgr"].name, f"digest={digest} acked=1 pending=0")]
    body = _call(w, "admin", "GET", card_path).json()
    assert body["approved"] == body["observed"] and body["diff"]["changed"] is False


def test_approving_a_stale_digest_is_409(w, monkeypatch):
    _manager_allowed(w, monkeypatch)
    aid = _create(w)["agent_id"]
    old = _rows(w)[0]["observed_digest"]
    # the agent changed its card (a new skill) and a replica observed it
    w.fake.change_card(lambda c: c["skills"].append({"id": "wire", "name": "Wire", "description": "moves money",
                                                     "tags": []}))
    card = json.dumps(w.fake.card())
    snap = a2a_core.handle({"v": 1, "op": "card_snapshot", "card": card})
    assert snap["ok"] and snap["digest"] != old
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        a2s.observe(conn, aid, snap["digest"], snap["canonical"], "r1", card_url=w.fake.card_url)
        conn.commit()
    for who, ws in (("admin", None), ("mgr", w.ws)):
        r = _call(w, who, "POST", f"/api/account/a2a-agents/{aid}/approve", {"digest": old}, workspace=ws)
        assert (r.status_code, r.json()) == (409, {"error": "card_changed"})
    for bad in ({"digest": "x"}, {"digest": old.upper()}, {}, {"digest": old, "force": True}):
        assert _call(w, "admin", "POST", f"/api/account/a2a-agents/{aid}/approve", bad).status_code == 400
    assert _sql(w, "SELECT status, approved_digest FROM cc_a2a_agents") == [("pending", None)]
    body = _call(w, "admin", "GET", f"/api/account/a2a-agents/{aid}/card").json()
    assert body["observed_digest"] == snap["digest"] and body["diff"]["skills"]["added"] == ["echo", "wire"]
    r = _call(w, "admin", "POST", f"/api/account/a2a-agents/{aid}/approve", {"digest": snap["digest"]})
    assert r.status_code == 200


def test_edit_disable_and_delete_withdraw_and_answer_replicas(w):
    aid = _create(w)["agent_id"]
    digest = _rows(w)[0]["observed_digest"]
    assert _call(w, "admin", "POST", f"/api/account/a2a-agents/{aid}/approve", {"digest": digest}).status_code == 200
    r = _call(w, "admin", "PATCH", f"/api/account/a2a-agents/{aid}", {"probe_ttl_s": 120, "caller_rpm": 30})
    assert r.json() == {"ok": True, "reset": False}
    r = _call(w, "admin", "PATCH", f"/api/account/a2a-agents/{aid}", {"credential_ref": "env:CC_A2A_SECRET_TOK2"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "reset": True, "probe": "upstream_credential_unavailable",
                        "replicas": {"acked": 1, "pending": 0}}
    row = _rows(w)[0]
    assert row["status"] == "pending" and row["approved_digest"] is None and row["observed_digest"] is None
    assert _sql(w, "SELECT detail FROM cc_audit_log WHERE action = 'a2a_agent_update' ORDER BY id") == [
        ("fields=caller_rpm,probe_ttl_s",), ("fields=credential_ref acked=1 pending=0",)]
    for bad in ({"status": "approved"}, {"disabled": "yes"}, {"disabled": True, "probe_ttl_s": 60}, {}):
        assert _call(w, "admin", "PATCH", f"/api/account/a2a-agents/{aid}", bad).status_code == 400, bad
    r = _call(w, "admin", "PATCH", f"/api/account/a2a-agents/{aid}", {"disabled": True})
    assert r.json() == {"ok": True, "replicas": {"acked": 1, "pending": 0}}
    assert _rows(w)[0]["status"] == "disabled"
    assert _call(w, "admin", "PATCH", f"/api/account/a2a-agents/{aid}", {"disabled": False}).status_code == 200
    assert _rows(w)[0]["status"] == "pending"
    r = _call(w, "admin", "DELETE", f"/api/account/a2a-agents/{aid}")
    assert r.json() == {"ok": True, "replicas": {"acked": 1, "pending": 0}}
    assert _call(w, "admin", "DELETE", f"/api/account/a2a-agents/{aid}").status_code == 404
    assert _call(w, "admin", "PATCH", f"/api/account/a2a-agents/{aid}", {"probe_ttl_s": 60}).status_code == 404
    assert _sql(w, "SELECT COUNT(*) FROM cc_a2a_agents") == [(0,)]
    assert _sql(w, "SELECT action FROM cc_audit_log WHERE resource_id = %s AND action IN "
                   "('a2a_agent_disable', 'a2a_agent_enable', 'a2a_agent_delete') ORDER BY id", (aid,)) == [
        ("a2a_agent_disable",), ("a2a_agent_enable",), ("a2a_agent_delete",)]


def test_caller_credentials_are_shown_once_and_disabling_revokes_them(w):
    aid = _create(w)["agent_id"]
    path = f"/api/account/a2a-agents/{aid}/caller"
    for bad in ({}, {"enabled": "yes"}, {"enabled": False, "workspaces": [w.ws]}, {"enabled": True, "x": 1}):
        assert _call(w, "admin", "POST", path, bad).status_code == 400, bad
    r = _call(w, "admin", "POST", path, {"enabled": True, "workspaces": ["ws_nope"]})
    assert (r.status_code, r.json()) == (400, {"error": "a workspace must be active and bind the agent's catalog"})
    r = _call(w, "admin", "POST", path, {"enabled": True, "workspaces": [w.ws]})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["principal_id"] == w.planner and out["client_id"].startswith("ccsp_") and len(out["client_secret"]) > 20
    secret = out["client_secret"]
    assert _sql(w, "SELECT kind, status FROM cc_principals WHERE principal_id = %s", (w.planner,)) == [
        ("agent", "active")]
    assert _sql(w, "SELECT ws_role FROM cc_workspace_members WHERE principal_id = %s", (w.planner,)) == [("operator",)]  # `user` is the legacy name; stored as operator since the role set grew
    row = _rows(w)[0]
    assert {k: row["caller"][k] for k in ("enabled", "credentials", "owner_principal_id")} == {
        "enabled": True, "credentials": 1, "owner_principal_id": None}
    assert row["caller"]["owner_chip"]["state"] == "unowned"  # the accountable owner chip rides with the caller state
    # shown once: no later answer, row or audit detail carries it
    later = [_call(w, "admin", "GET", "/api/account/a2a-agents").text,
             _call(w, "admin", "GET", f"/api/account/a2a-agents/{aid}/card").text,
             _call(w, "alice", "GET", f"/api/w/{w.ws}/agents").text]
    assert not any(secret in t for t in later)
    assert secret not in json.dumps(_sql(w, "SELECT * FROM cc_service_credentials"), default=str)
    assert secret not in json.dumps(_sql(w, "SELECT detail FROM cc_audit_log"), default=str)
    r = _call(w, "admin", "POST", path, {"enabled": False})
    assert r.json() == {"ok": True, "revoked": 1, "replicas": {"acked": 1, "pending": 0}}
    assert _sql(w, "SELECT status FROM cc_principals WHERE principal_id = %s", (w.planner,)) == [("disabled",)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_service_credentials WHERE principal_id = %s AND revoked_at IS NULL",
                (w.planner,)) == [(0,)]
    assert {k: v for k, v in _rows(w)[0]["caller"].items() if k in ("enabled", "credentials")} == {"enabled": False, "credentials": 0}
    # an agent that never was a caller: nothing to revoke; an unknown agent: 404
    other = _create(w, asset=w.helper)["agent_id"]
    assert _call(w, "admin", "POST", f"/api/account/a2a-agents/{other}/caller", {"enabled": False}).json() == {
        "ok": True, "revoked": 0}
    assert _call(w, "admin", "POST", _fill("/api/account/a2a-agents/{agent_id}/caller", w),
                 {"enabled": True, "workspaces": [w.ws]}).status_code == 404
    assert [a for (a,) in _sql(w, "SELECT action FROM cc_audit_log WHERE action LIKE 'a2a_agent_caller_%%' "
                                  "ORDER BY id")] == ["a2a_agent_caller_enable", "a2a_agent_caller_disable",
                                                      "a2a_agent_caller_disable"]


def test_workspace_list_shows_status_paths_and_may_call_never_the_upstream(w):
    aid = _create(w)["agent_id"]
    _create(w, asset=w.helper, credential_ref=None)
    path = f"/api/w/{w.ws}/agents"
    pending = _call(w, "alice", "GET", path).json()["agents"]
    assert [(a["name"], a["status"], a["may_call"], a["reason"]) for a in pending] == [
        ("helper", "pending", False, "agent_pending"), ("planner", "pending", False, "agent_pending")]
    digest = next(r for r in _rows(w) if r["agent_id"] == aid)["observed_digest"]
    assert _call(w, "admin", "POST", f"/api/account/a2a-agents/{aid}/approve", {"digest": digest}).status_code == 200
    rows = _call(w, "alice", "GET", path).json()["agents"]
    pl = next(a for a in rows if a["name"] == "planner")
    assert set(pl) == {"agent_id", "asset_id", "name", "status", "url", "card_path", "may_call", "reason",
                       "catalog_id", "catalog_name", "namespace_id", "namespace_name"}
    loc = {k: pl.pop(k) for k in ("catalog_id", "catalog_name", "namespace_id", "namespace_name")}
    assert (loc["catalog_name"], loc["namespace_name"]) == ("Finance", "Payments")
    assert loc["catalog_id"].startswith("cat_") and loc["namespace_id"].startswith("ns_")
    assert pl == {"agent_id": aid, "asset_id": w.planner, "name": "planner", "status": "approved",
                  "url": f"/a2a/{w.ws}/planner", "card_path": f"/a2a/{w.ws}/planner/.well-known/agent-card.json",
                  "may_call": True, "reason": None}
    # the manager browses only the asset it has a grant on (and may call it: manage includes read); bob sees nothing
    mgr = _call(w, "mgr", "GET", path).json()["agents"]
    assert [(a["name"], a["may_call"]) for a in mgr] == [("planner", True)]
    assert _call(w, "bob", "GET", path).json() == {"agents": []}
    r = _call(w, "out", "GET", path)
    assert (r.status_code, r.json()) == (404, {"error": "workspace_not_found"})
    for who in ("alice", "mgr", "bob"):
        text = _call(w, who, "GET", path).text
        assert w.fake.base not in text and "127.0.0.1" not in text and "CC_A2A_SECRET" not in text


def test_no_answer_carries_a_secret_a_ticket_a_push_token_or_the_upstream_for_non_admins(w, monkeypatch):
    _manager_allowed(w, monkeypatch)
    aid = _create(w)["agent_id"]
    digest = _rows(w)[0]["observed_digest"]
    _call(w, "admin", "POST", f"/api/account/a2a-agents/{aid}/approve", {"digest": digest})
    # a task with a ticket and a push config exist in the store
    import psycopg
    tid = "a2at_" + secrets.token_urlsafe(16)[:22]
    chain = [w.users["alice"].name]
    push_token = "pushtok_" + secrets.token_urlsafe(24)
    with psycopg.connect(w.dsn) as conn:
        cd = a2s.chain_digest(chain)
        a2s.create_task(conn, workspace_id=w.ws, task_id=tid, agent_id=aid, origin_principal=chain[0], chain=chain,
                        chain_digest=cd, depth=0, limits=None, open_limit=8)
        ticket = a2s.issue_ticket(conn, workspace_id=w.ws, task_id=tid, chain=chain + [w.planner],
                                  audience=w.planner, epoch=1,
                                  recheck={"asset_id": w.planner, "max_depth": 3, "callers": chain})
        a2s.create_push_config(conn, config_id="a2ap_" + secrets.token_urlsafe(16)[:22], workspace_id=w.ws,
                               task_id=tid, agent_id=aid, origin_principal=chain[0], digest=cd,
                               url="https://hooks.example.com/cb", token_digest=a2s.token_hash(push_token),
                               chain=chain)
        conn.commit()
    _call(w, "admin", "GET", "/api/account/a2a-agents")
    _call(w, "admin", "GET", f"/api/account/a2a-agents/{aid}/card")
    _call(w, "mgr", "GET", f"/api/account/a2a-agents/{aid}/card", workspace=w.ws)
    _call(w, "mgr", "POST", f"/api/account/a2a-agents/{aid}/probe", workspace=w.ws)
    for who in ("alice", "mgr", "bob"):
        _call(w, who, "GET", f"/api/w/{w.ws}/agents")
    _call(w, "admin", "PATCH", f"/api/account/a2a-agents/{aid}", {"credential_ref": "env:CC_A2A_SECRET_TOK"})
    for who, text in w.seen:
        assert SECRET not in text and ticket not in text and push_token not in text, who
        assert a2s.token_hash(push_token) not in text and "cca2a_" not in text, who
        if who != "admin":
            assert w.fake.base not in text and w.fake.card_url not in text and "CC_A2A_SECRET" not in text, who
    details = " ".join(d for (d,) in _sql(w, "SELECT detail FROM cc_audit_log WHERE action LIKE 'a2a_agent_%%'"))
    assert SECRET not in details and w.fake.base not in details and "CC_A2A_SECRET" not in details
    assert json.dumps(_sql(w, "SELECT * FROM cc_a2a_agents"), default=str).count(SECRET) == 0


def test_probe_again_is_for_org_admins_and_managers_only(w, monkeypatch):
    _manager_allowed(w, monkeypatch)
    w.fake.raw_card = "not json"
    aid = _create(w)["agent_id"]
    path = f"/api/account/a2a-agents/{aid}/probe"
    w.fake.raw_card = None
    assert _call(w, "alice", "POST", path, workspace=w.ws).json() == {"error": "manage_required"}
    for who, ws in (("bob", w.ws), ("out", w.ws), ("mgr", None)):
        assert _call(w, who, "POST", path, workspace=ws).status_code == 404, who
    assert _sql(w, "SELECT COUNT(*) FROM cc_a2a_cards") == [(0,)]
    r = _call(w, "mgr", "POST", path, workspace=w.ws)
    assert (r.status_code, r.json()) == (200, {"ok": True, "probe": "observed"})
    assert _sql(w, "SELECT COUNT(*) FROM cc_a2a_cards") == [(1,)]
    assert _call(w, "admin", "POST", path).json() == {"ok": True, "probe": "observed"}
    assert _call(w, "admin", "POST", _fill("/api/account/a2a-agents/{agent_id}/probe", w)).status_code == 404
    assert _sql(w, "SELECT detail FROM cc_audit_log WHERE action = 'a2a_agent_probe' ORDER BY id")[0] == (
        "probe=observed",)
