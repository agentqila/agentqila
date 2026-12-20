"""Gateway control plane API (C3 R3 gateways Task 9) on a scratch Postgres database, shared mode: every route is in
both tables and answers 404 in local mode; every route is org admins' only (workspace admins, members and outsiders
get 403); a secret value in a reference field is 400 with a fixed message; answers carry reference names, never their
contents, and an issued key only in the issuing answer; Portkey + asserted is 400; withdrawals answer the replica
acknowledgement and are never blocked by a tightened environment; every write writes one audit row of ids and codes;
the on-demand reconciliation runs in the background (202) and a second request while it runs is 409."""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from fastapi.routing import APIRoute  # noqa: E402

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import gateway_store as gs  # noqa: E402
from context_compiler import idp_store  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ACCOUNT, ROUTE_SCOPES  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

G = "/api/account/gateways/{gateway_id}"
ROUTES = {
    ("GET", "/api/account/gateways"), ("POST", "/api/account/gateways"), ("PATCH", G), ("DELETE", G),
    ("GET", G + "/workspace-keys/{workspace_id}"), ("PUT", G + "/workspace-keys/{workspace_id}"),
    ("DELETE", G + "/workspace-keys/{workspace_id}"), ("POST", G + "/keys"), ("DELETE", G + "/keys/{token_id}"),
    ("GET", G + "/config-snippet"), ("POST", G + "/reconcile"), ("GET", G + "/reconcile"),
    ("GET", "/api/account/cost/reconciliation"), ("GET", "/api/account/cost/reconciliation/{gateway_id}"),
}
SECRET = "sk-live-ZZMARKZZ-0123456789abcdef0123456789abcdef"
REF_MSG = "invalid credential reference: use env:CC_GW_SECRET_<NAME> or file:<path inside CC_GATEWAY_SECRETS_DIR>"
LITELLM = "https://litellm.example.com"
PORTKEY = "https://gw.portkey.example.com/v1"


@pytest.fixture
def w(monkeypatch):
    """Shared mode. ws_fin with wsadmin (workspace admin) and member; out (no workspace); admin (org admin). A service
    principal `sp` is a member of ws_fin. env:CC_GW_SECRET_LOG / _KEY hold secret values. One live proxy replica."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    for k in ("CC_GATEWAY_ALLOWED_HOSTS", "CC_GATEWAY_ALLOW_LOOPBACK_HTTP", "CC_GATEWAY_SECRETS_DIR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CC_GW_SECRET_LOG", SECRET)
    monkeypatch.setenv("CC_GW_SECRET_KEY", SECRET + "2")
    with scratch_dsn("cc_gwapi") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        roles = {"admin": Role.ADMIN, "wsadmin": Role.VIEWER, "member": Role.VIEWER, "out": Role.VIEWER}
        users = {n: make_user(app, r) for n, r in roles.items()}
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(users[n].name, r, True) for n, r in roles.items()], complete=False)
            ws = wstore.create_workspace(conn, "Fin team", "", [], None, [users["member"].name],
                                         [users["wsadmin"].name], False, "setup")
            sp = idp_store.create_service_principal(conn, "gw-sp", "setup")["principal_id"]
            wstore.set_member(conn, ws, sp, "user", "setup")
            conn.execute("""INSERT INTO cc_dataplane_replicas (replica_id, kind, started_at, heartbeat_at, auth_epoch)
                            VALUES ('r1', 'proxy', NOW(), NOW(), 1000000000)""")
            conn.commit()
        yield SimpleNamespace(app=app, dsn=dsn, users=users, ws=ws, sp=sp, c=remote_client(app), seen=[])


def _call(w, who, method, path, body=None):
    kw = {"headers": auth(w.users[who].token)}
    if body is not None:
        kw["json"] = body
    r = w.c.request(method, path, **kw)
    w.seen.append(r.text)
    return r


def _sql(w, q, args=()):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        cur = conn.execute(q, args)
        return cur.fetchall() if cur.description else []


def _create(w, **kw):
    body = {"name": "lite", "kind": "litellm", "base_url": LITELLM, "log_credential_ref": "env:CC_GW_SECRET_LOG", **kw}
    r = _call(w, "admin", "POST", "/api/account/gateways", body)
    assert r.status_code == 200, r.text
    return r.json()["gateway_id"]


def _inbound(w, **kw):
    return _create(w, inbound=True, principal_id=w.sp, **kw)


def _fill(path, w, gid="gw_" + "0" * 16):
    return (path.replace("{gateway_id}", gid).replace("{workspace_id}", w.ws)
            .replace("{token_id}", "tok_x"))


def _audit(w, action):
    return _sql(w, "SELECT actor, resource_id, detail FROM cc_audit_log WHERE action = %s ORDER BY id", (action,))


def _replicas(r):
    return r.json().get("replicas")


# --- tables, local mode, permission matrix ---------------------------------------------------------------------------

def test_every_route_is_in_both_tables_as_account_config(w):
    served = {(m, r.path) for r in w.app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    assert {k for k in served if "/gateways" in k[1] or "/reconciliation" in k[1]} == ROUTES
    for k in ROUTES:
        assert ROUTE_PERMISSIONS[k] == "config" and ROUTE_SCOPES[k] == ACCOUNT, k


def test_reconciliation_is_not_taken_for_a_workspace_id(w):
    r = _call(w, "admin", "GET", "/api/account/cost/reconciliation")
    assert r.status_code == 200 and r.json() == {"window": "period", "gateways": []}


def test_local_mode_answers_404_on_every_route(monkeypatch):
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    with scratch_dsn("cc_gwapi_local") as dsn:
        import psycopg
        from context_compiler.metrics.postgres import SCHEMA_SQL
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            conn.commit()
        app = server.create_app(dsn)
        admin = make_user(app, Role.ADMIN)
        c = remote_client(app)
        for method, path in ROUTES:
            p = (path.replace("{gateway_id}", "gw_" + "0" * 16).replace("{workspace_id}", "ws_default")
                 .replace("{token_id}", "tok_x"))
            body = {} if method in ("POST", "PATCH", "PUT") else None
            r = c.request(method, p, headers=auth(admin.token), **({"json": body} if body is not None else {}))
            assert (r.status_code, r.json()["error"]) == (404, "gateway_shared_only"), (method, path, r.text)


def test_every_route_is_org_admins_only(w):
    gid = _inbound(w)
    for who in ("wsadmin", "member", "out"):
        for method, path in ROUTES:
            body = {} if method in ("POST", "PATCH", "PUT") else None
            r = _call(w, who, method, _fill(path, w, gid), body)
            assert r.status_code == 403, (who, method, path, r.text)
    assert _sql(w, "SELECT name, inbound FROM cc_gateways") == [("lite", True)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_gateway_keys") == [(0,)]


# --- registration -----------------------------------------------------------------------------------------------------

def test_create_lists_reference_names_and_audits_ids_only(w):
    gid = _inbound(w, litellm_key_header_name="X-Team-Key", default_key_ref="env:CC_GW_SECRET_KEY")
    rows = _call(w, "admin", "GET", "/api/account/gateways").json()["gateways"]
    assert len(rows) == 1
    g = rows[0]
    assert g["gateway_id"] == gid and g["kind"] == "litellm" and g["inbound"] is True and g["principal_id"] == w.sp
    assert g["log_credential_ref"] == "env:CC_GW_SECRET_LOG" and g["default_key_ref"] == "env:CC_GW_SECRET_KEY"
    assert g["litellm_key_header_name"] == "x-team-key"
    assert g["keys"] == [] and g["workspace_keys"] == [] and g["relays"] is False
    [(actor, resource, detail)] = _audit(w, "gateway_create")
    assert actor == w.users["admin"].name and resource == gid and detail.startswith("org=org_default kind=litellm")
    assert SECRET not in detail and LITELLM not in detail


@pytest.mark.parametrize("ref", [SECRET, "Bearer " + SECRET, "env:" + SECRET, "env:PATH", "env:CC_GATEWAY_SECRETS_DIR",
                                 "file:/etc/passwd", 12])
@pytest.mark.parametrize("field", ["log_credential_ref", "default_key_ref", "assertion_secret_ref"])
def test_a_secret_value_in_a_reference_field_is_400_with_a_fixed_message(w, ref, field):
    r = _call(w, "admin", "POST", "/api/account/gateways",
              {"name": "g", "kind": "litellm", "base_url": LITELLM, field: ref})
    assert (r.status_code, r.json()) == (400, {"error": REF_MSG})
    gid = _create(w)
    r = _call(w, "admin", "PATCH", f"/api/account/gateways/{gid}", {field: ref})
    assert (r.status_code, r.json()) == (400, {"error": REF_MSG})
    r = _call(w, "admin", "PUT", f"/api/account/gateways/{gid}/workspace-keys/{w.ws}", {"key_ref": ref})
    assert (r.status_code, r.json()) == (400, {"error": REF_MSG})
    assert all(SECRET not in t for t in w.seen)
    assert _sql(w, "SELECT COUNT(*) FROM cc_gateway_workspace_keys") == [(0,)]


def test_portkey_asserted_is_400(w):
    r = _call(w, "admin", "POST", "/api/account/gateways",
              {"name": "pk", "kind": "portkey", "base_url": PORTKEY, "inbound": True, "principal_id": w.sp,
               "inbound_identity": "asserted", "assertion_secret_ref": "env:CC_GW_SECRET_KEY"})
    assert r.status_code == 400 and "portkey" in r.json()["error"]
    assert _sql(w, "SELECT COUNT(*) FROM cc_gateways") == [(0,)]


@pytest.mark.parametrize("body,code", [
    ({"name": "g", "kind": "litellm", "base_url": LITELLM, "api_key": SECRET}, 400),
    ({"name": "g", "kind": "litellm", "base_url": "http://litellm.example.com/?k=" + SECRET}, 400),
    ({"name": "g", "kind": "litellm", "base_url": LITELLM, "litellm_key_header_name": "Bad Header"}, 400),
    ({"name": "g", "kind": "litellm", "base_url": LITELLM, "litellm_key_header_name": "x-cc-token"}, 400),
    ({"name": "g", "kind": "litellm", "base_url": LITELLM, "org_id": "org_nope"}, 400),
    ({"name": "g", "kind": "other", "base_url": LITELLM}, 400),
])
def test_bad_registrations_are_400_without_the_input(w, body, code):
    r = _call(w, "admin", "POST", "/api/account/gateways", body)
    assert r.status_code == code, r.text
    assert SECRET not in r.text
    assert _sql(w, "SELECT COUNT(*) FROM cc_gateways") == [(0,)]


def test_unknown_gateway_is_404(w):
    gid = "gw_" + "1" * 16
    for method, path in [("PATCH", G), ("DELETE", G), ("GET", G + "/config-snippet"), ("POST", G + "/keys"),
                         ("GET", G + "/workspace-keys/{workspace_id}"), ("PUT", G + "/workspace-keys/{workspace_id}"),
                         ("GET", "/api/account/cost/reconciliation/{gateway_id}"), ("POST", G + "/reconcile")]:
        body = {"name": "x"} if method == "PATCH" else (
            {"workspace_id": w.ws, "name": "k"} if path.endswith("/keys") else (
                {"key_ref": "env:CC_GW_SECRET_KEY"} if method == "PUT" else None))
        r = _call(w, "admin", method, _fill(path, w, gid), body)
        assert r.status_code == 404, (method, path, r.text)
    assert _call(w, "admin", "PATCH", "/api/account/gateways/nope", {"name": "x"}).status_code == 404


def test_a_rename_does_not_withdraw_and_is_audited_with_field_names(w):
    gid = _create(w)
    r = _call(w, "admin", "PATCH", f"/api/account/gateways/{gid}", {"name": "lite2"})
    assert r.json() == {"ok": True, "changed": True}
    [(_, resource, detail)] = _audit(w, "gateway_update")
    assert resource == gid and detail == "fields=name changed=true"


# --- withdrawals ------------------------------------------------------------------------------------------------------

def test_withdrawals_answer_replicas_and_are_not_blocked_by_a_tightened_environment(w, monkeypatch):
    gid = _inbound(w, source_cidrs=["10.0.0.0/8"], outbound=True, default_key_ref="env:CC_GW_SECRET_KEY")
    r = _call(w, "admin", "PUT", f"/api/account/gateways/{gid}/workspace-keys/{w.ws}",
              {"key_ref": "env:CC_GW_SECRET_KEY"})
    assert r.json() == {"ok": True}  # a new key takes nothing away
    # the environment no longer admits the gateway's host nor file references
    monkeypatch.setenv("CC_GATEWAY_ALLOWED_HOSTS", ".elsewhere.example")
    for body in ({"source_cidrs": ["10.1.0.0/16"]}, {"inbound": False}, {"outbound": False}):
        r = _call(w, "admin", "PATCH", f"/api/account/gateways/{gid}", body)
        assert r.status_code == 200, r.text
        assert r.json() == {"ok": True, "changed": True, "replicas": {"acked": 1, "pending": 0}}
    r = _call(w, "admin", "DELETE", f"/api/account/gateways/{gid}/workspace-keys/{w.ws}")
    assert r.json() == {"ok": True, "replicas": {"acked": 1, "pending": 0}}
    r = _call(w, "admin", "DELETE", f"/api/account/gateways/{gid}/workspace-keys/{w.ws}")
    assert r.status_code == 404
    r = _call(w, "admin", "DELETE", f"/api/account/gateways/{gid}")
    assert r.json() == {"ok": True, "replicas": {"acked": 1, "pending": 0}}
    assert _sql(w, "SELECT COUNT(*) FROM cc_gateways") == [(0,)]
    updates = _audit(w, "gateway_update")
    assert [d for _, _, d in updates] == [
        "fields=source_cidrs changed=true acked=1 pending=0", "fields=inbound changed=true acked=1 pending=0",
        "fields=outbound changed=true acked=1 pending=0"]
    assert [d for _, _, d in _audit(w, "gateway_workspace_key_remove")] == [f"workspace={w.ws} acked=1 pending=0"]
    assert [d for _, _, d in _audit(w, "gateway_delete")] == ["acked=1 pending=0"]


def test_workspace_keys_are_reference_names_and_replacing_one_withdraws(w):
    gid = _create(w, kind="portkey", base_url=PORTKEY)
    url = f"/api/account/gateways/{gid}/workspace-keys/{w.ws}"
    assert _call(w, "admin", "GET", url).status_code == 404
    assert _call(w, "admin", "PUT", url, {"key_ref": "env:CC_GW_SECRET_KEY",
                                          "virtual_key_ref": "env:CC_GW_SECRET_LOG"}).json() == {"ok": True}
    assert _call(w, "admin", "GET", url).json() == {"gateway_id": gid, "workspace_id": w.ws,
                                                     "key_ref": "env:CC_GW_SECRET_KEY",
                                                     "virtual_key_ref": "env:CC_GW_SECRET_LOG"}
    r = _call(w, "admin", "PUT", url, {"key_ref": "env:CC_GW_SECRET_LOG"})
    assert r.json() == {"ok": True, "replicas": {"acked": 1, "pending": 0}}
    assert _call(w, "admin", "PUT", url, {"virtual_key_ref": "env:CC_GW_SECRET_LOG"}).status_code == 400
    assert all(SECRET not in t for t in w.seen)


def test_malformed_and_unknown_workspaces_answer_the_same_on_workspace_key_routes(w):
    import psycopg
    gid = _create(w)
    with psycopg.connect(w.dsn) as conn:  # a workspace of another organization is unknown here too
        conn.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_other', 'Other')")
        conn.execute("""INSERT INTO cc_workspaces (workspace_id, org_id, name, created_by)
                        VALUES ('ws_other', 'org_other', 'Other', 'setup')""")
        conn.commit()
    for ws in ("ws_nope", "nope", "ws_bad-id", "ws_other"):
        for method, body in (("GET", None), ("PUT", {"key_ref": "env:CC_GW_SECRET_KEY"}), ("DELETE", None)):
            r = _call(w, "admin", method, f"/api/account/gateways/{gid}/workspace-keys/{ws}", body)
            assert (r.status_code, r.json()) == (404, {"error": "workspace_not_found"}), (ws, method, r.text)
    # a known workspace without a key is a different, honest answer
    r = _call(w, "admin", "GET", f"/api/account/gateways/{gid}/workspace-keys/{w.ws}")
    assert (r.status_code, r.json()) == (404, {"error": "no workspace key"})
    assert _sql(w, "SELECT COUNT(*) FROM cc_gateway_workspace_keys") == [(0,)]


# --- gateway keys -----------------------------------------------------------------------------------------------------

def test_an_issued_key_is_shown_once_listed_by_prefix_and_revoked_with_replicas(w):
    gid = _inbound(w)
    r = _call(w, "admin", "POST", f"/api/account/gateways/{gid}/keys", {"workspace_id": w.ws, "name": "litellm-prod",
                                                                        "expires_days": 30})
    assert r.status_code == 200, r.text
    issued = r.json()
    token, tid = issued["token"], issued["token_id"]
    assert token.startswith("ccwt_") and set(issued) == {"ok", "token", "token_id", "prefix", "expires_at"}
    [(_, resource, detail)] = _audit(w, "gateway_key_issue")
    assert resource == gid and detail == f"token={tid} workspace={w.ws}"
    after = len(w.seen)
    g = _call(w, "admin", "GET", "/api/account/gateways").json()["gateways"][0]
    [k] = g["keys"]
    assert k["token_id"] == tid and k["prefix"] == issued["prefix"] and k["status"] == "active"
    assert k["workspace_id"] == w.ws and "token" not in k
    _call(w, "admin", "GET", f"/api/account/gateways/{gid}/config-snippet")
    _call(w, "admin", "GET", "/api/account/cost/reconciliation")
    assert all(token not in t for t in w.seen[after:])
    assert all(token not in (d or "") for _, _, d in _sql(w, "SELECT actor, resource_id, detail FROM cc_audit_log"))
    r = _call(w, "admin", "DELETE", f"/api/account/gateways/{gid}/keys/{tid}")
    assert r.json() == {"ok": True, "replicas": {"acked": 1, "pending": 0}}
    assert _call(w, "admin", "DELETE", f"/api/account/gateways/{gid}/keys/{tid}").status_code == 404
    assert [d for _, _, d in _audit(w, "gateway_key_revoke")] == [f"token={tid} acked=1 pending=0"]


def test_key_issue_refusals(w):
    gid = _inbound(w)
    url = f"/api/account/gateways/{gid}/keys"
    assert _call(w, "admin", "POST", url, {"workspace_id": w.ws}).status_code == 400
    assert _call(w, "admin", "POST", url, {"workspace_id": w.ws, "name": "k", "expires_days": 91}).status_code == 400
    assert _call(w, "admin", "POST", url, {"workspace_id": w.ws, "name": "k", "expires_days": "30"}).status_code == 400
    assert _call(w, "admin", "POST", url, {"workspace_id": "ws_default", "name": "k"}).status_code == 400  # not a member
    for i in range(2):
        assert _call(w, "admin", "POST", url, {"workspace_id": w.ws, "name": f"k{i}"}).status_code == 200
    r = _call(w, "admin", "POST", url, {"workspace_id": w.ws, "name": "k3"})
    assert (r.status_code, r.json()) == (400, {"error": "at most 2 live keys per gateway"})
    plain = _create(w, name="no-sp")
    assert _call(w, "admin", "POST", f"/api/account/gateways/{plain}/keys",
                 {"workspace_id": w.ws, "name": "k"}).status_code == 400


# --- configuration snippets -------------------------------------------------------------------------------------------

def test_config_snippets_use_placeholders_never_a_value(w):
    lite = _inbound(w, inbound_identity="user_token", outbound=True, default_key_ref="env:CC_GW_SECRET_KEY")
    token = _call(w, "admin", "POST", f"/api/account/gateways/{lite}/keys", {"workspace_id": w.ws, "name": "k"}
                  ).json()["token"]
    s = _call(w, "admin", "GET", f"/api/account/gateways/{lite}/config-snippet").json()
    assert s["gateway_id"] == lite and "placeholders" not in s
    by = {x["direction"]: x for x in s["snippets"]}
    assert by["outbound"]["placeholders"] == []
    # LiteLLM's own env idiom for the key; the proxy URL is an explicit stand-in that must be replaced
    assert by["inbound"]["placeholders"] == ["os.environ/CC_GATEWAY_KEY", "https://REPLACE-WITH-CC-PROXY-HOST"]
    assert by["outbound"]["text"].startswith("# AgentQila") and f"CC_UPSTREAM={LITELLM}" in by["outbound"]["text"]
    text = by["inbound"]["text"]
    assert by["inbound"]["target"] == "litellm" and "model_list:" in text and "api_key: os.environ/CC_GATEWAY_KEY" in text
    assert "api_base: https://REPLACE-WITH-CC-PROXY-HOST" + chr(10) in text
    assert "api_base: https://REPLACE-WITH-CC-PROXY-HOST/v1" in text
    assert "${" not in text
    assert "forward_client_headers_to_llm_api: true" in text
    _call(w, "admin", "PATCH", f"/api/account/gateways/{lite}",
          {"inbound_identity": "asserted", "assertion_secret_ref": "env:CC_GW_SECRET_KEY"})
    text = _call(w, "admin", "GET", f"/api/account/gateways/{lite}/config-snippet").json()["snippets"][1]["text"]
    assert "litellm_gateway.proxy_handler_instance" in text and f"CC_LITELLM_GATEWAY_ID: {lite}" in text
    pk = _create(w, name="pk", kind="portkey", base_url=PORTKEY, inbound=True, principal_id=w.sp,
                 inbound_identity="user_token")
    [sn] = _call(w, "admin", "GET", f"/api/account/gateways/{pk}/config-snippet").json()["snippets"]
    assert sn["target"] == "portkey" and '"custom_host": "https://REPLACE-WITH-CC-PROXY-HOST"' in sn["text"]
    assert '"api_key": "REPLACE-WITH-CC-GATEWAY-KEY"' in sn["text"] and "x-cc-user-token" in sn["text"]
    assert sn["placeholders"] == ["REPLACE-WITH-CC-GATEWAY-KEY", "https://REPLACE-WITH-CC-PROXY-HOST"]
    assert all(SECRET not in t and token not in t for t in w.seen[2:])  # [1] is the issuing answer


def test_a_gateway_both_outbound_and_inbound_forwards_the_hop_marker(w):
    """I4: AQ -> gateway -> AQ: the outer AQ sends X-CC-Hop, so the gateway must forward it to the inner AQ, or the
    relay is charged twice. The snippet of a two-way gateway forwards it; a one-way gateway's does not mention it."""
    import json as _json
    lite = _inbound(w, name="lite2", inbound_identity="gateway_only", outbound=True,
                    default_key_ref="env:CC_GW_SECRET_KEY")
    by = {x["direction"]: x for x in
          _call(w, "admin", "GET", f"/api/account/gateways/{lite}/config-snippet").json()["snippets"]}
    text = by["inbound"]["text"]
    assert "forward_client_headers_to_llm_api: true" in text and "x-cc-hop" in text.lower()
    assert _call(w, "admin", "DELETE", f"/api/account/gateways/{lite}").status_code == 200  # one outbound per install
    one_way = _inbound(w, name="lite3", inbound_identity="gateway_only")
    [sn] = _call(w, "admin", "GET", f"/api/account/gateways/{one_way}/config-snippet").json()["snippets"]
    assert "forward_client_headers_to_llm_api" not in sn["text"] and "x-cc-hop" not in sn["text"].lower()
    for mode, want in (("user_token", ["x-cc-user-token", "x-cc-hop"]), ("gateway_only", ["x-cc-hop"])):
        pk = _create(w, name="pk-" + mode, kind="portkey", base_url=PORTKEY, inbound=True, principal_id=w.sp,
                     inbound_identity=mode, outbound=True, default_key_ref="env:CC_GW_SECRET_KEY")
        sn = {x["direction"]: x for x in
              _call(w, "admin", "GET", f"/api/account/gateways/{pk}/config-snippet").json()["snippets"]}["inbound"]
        assert _json.loads(sn["text"])["forward_headers"] == want
        assert _call(w, "admin", "DELETE", f"/api/account/gateways/{pk}").status_code == 200
    pk = _create(w, name="pk-in", kind="portkey", base_url=PORTKEY, inbound=True, principal_id=w.sp,
                 inbound_identity="gateway_only")
    [sn] = _call(w, "admin", "GET", f"/api/account/gateways/{pk}/config-snippet").json()["snippets"]
    assert "forward_headers" not in _json.loads(sn["text"])


# --- reconciliation ---------------------------------------------------------------------------------------------------

def _run(w, gid, verdict="drift", hours_ago=1):
    import psycopg
    end = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    with psycopg.connect(w.dsn) as conn:
        rid = gs.record_reconciliation(conn, gid, "outbound", end - timedelta(minutes=15), end,
                                       {"cc_micros": 100, "gw_micros": 103}, {"price_mismatch": 1},
                                       [{"cc_request_id": "req_1", "class": "price_mismatch"}], verdict, None)
        conn.commit()
    return rid


def test_reconciliation_routes_list_runs_and_the_gateway_route_adds_discrepancies(w):
    gid = _create(w, outbound=True)
    rid = _run(w, gid)
    old = _run(w, gid, "ok", hours_ago=24 * 20)
    r = _call(w, "admin", "GET", "/api/account/cost/reconciliation?window=7d").json()
    [g] = r["gateways"]
    assert r["window"] == "7d" and g["gateway_id"] == gid and [x["run_id"] for x in g["runs"]] == [rid]
    assert g["runs"][0]["verdict"] == "drift" and g["runs"][0]["classes"] == {"price_mismatch": 1}
    assert "discrepancies" not in g["runs"][0]
    r = _call(w, "admin", "GET", f"/api/account/cost/reconciliation/{gid}?window=30d").json()
    assert [x["run_id"] for x in r["runs"]] == [rid, old]
    assert r["runs"][0]["discrepancies"] == [{"cc_request_id": "req_1", "class": "price_mismatch"}]
    assert _call(w, "admin", "GET", "/api/account/cost/reconciliation?window=1y").status_code == 400


def test_reconciliation_views_filter_in_sql_cap_and_flag_truncation(w, monkeypatch):
    import psycopg
    from context_compiler import gateway_api
    gid = _create(w, outbound=True)
    end = datetime.now(timezone.utc) - timedelta(minutes=5)
    with psycopg.connect(w.dsn) as conn:
        conn.execute("""INSERT INTO cc_gateway_reconciliations (run_id, gateway_id, direction, window_start,
                        window_end, totals, classes, discrepancies, verdict, error)
                        SELECT 'gr_' || lpad(to_hex(i), 16, '0'), %(g)s, 'outbound',
                               %(e)s - make_interval(mins => 60 * i + 60), %(e)s - make_interval(mins => 60 * i),
                               '{}'::jsonb, '{}'::jsonb, '[{"gw_id": "row"}]'::jsonb, 'ok', NULL
                        FROM generate_series(0, 599) AS i""", {"g": gid, "e": end})  # 600 runs over 25 days
        conn.commit()
    r = _call(w, "admin", "GET", "/api/account/cost/reconciliation?window=30d").json()
    [g] = r["gateways"]
    assert len(g["runs"]) == 600 and g["truncated"] is False and "discrepancies" not in g["runs"][0]
    r = _call(w, "admin", "GET", f"/api/account/cost/reconciliation/{gid}?window=30d").json()
    assert len(r["runs"]) == 600 and r["truncated"] is False and r["runs"][0]["discrepancies"] == [{"gw_id": "row"}]
    r = _call(w, "admin", "GET", f"/api/account/cost/reconciliation/{gid}?window=7d").json()
    assert len(r["runs"]) == 7 * 24 and r["truncated"] is False
    monkeypatch.setattr(gateway_api, "RUNS_MAX", 50)
    r = _call(w, "admin", "GET", "/api/account/cost/reconciliation?window=30d").json()
    assert len(r["gateways"][0]["runs"]) == 50 and r["gateways"][0]["truncated"] is True
    r = _call(w, "admin", "GET", f"/api/account/cost/reconciliation/{gid}?window=30d").json()
    assert len(r["runs"]) == 50 and r["truncated"] is True


class _Stub:
    def __init__(self, answer=()):
        self.release, self.entered, self.calls, self.answer = threading.Event(), threading.Event(), [], answer

    def run_now(self, gateway_id):
        self.calls.append(gateway_id)
        self.entered.set()
        assert self.release.wait(10)
        return None if self.answer is None else list(self.answer)


def _wait_status(w, gid, status):
    import time
    for _ in range(200):
        r = _call(w, "admin", "GET", f"/api/account/gateways/{gid}/reconcile").json()
        if r.get("status") == status:
            return r
        time.sleep(0.02)
    raise AssertionError(r)


def test_reconcile_runs_in_the_background_and_a_second_request_is_409(w):
    gid = _create(w, outbound=True)
    stub = w.app.state.gateway_reconciler = _Stub([{"direction": "outbound", "run_id": "gr_1", "verdict": "ok",
                                                    "error": None, "late_matched": 0}])
    assert _call(w, "admin", "GET", f"/api/account/gateways/{gid}/reconcile").status_code == 404
    r = _call(w, "admin", "POST", f"/api/account/gateways/{gid}/reconcile")
    assert r.status_code == 202 and r.json()["status"] == "running"  # answered while the run is held
    job = r.json()["job_id"]
    assert stub.entered.wait(5)
    r = _call(w, "admin", "POST", f"/api/account/gateways/{gid}/reconcile")
    assert (r.status_code, r.json()) == (409, {"error": "reconcile_running", "job_id": job})
    stub.release.set()
    done = _wait_status(w, gid, "done")
    assert done == {"job_id": job, "gateway_id": gid, "status": "done", "error": None,
                    "runs": [{"direction": "outbound", "run_id": "gr_1", "verdict": "ok", "error": None}]}
    assert stub.calls == [gid]
    assert [(res, d) for _, res, d in _audit(w, "gateway_reconcile")] == [(gid, f"job={job}")]


def test_reconcile_busy_failed_and_unavailable(w):
    gid = _create(w, outbound=True)
    stub = w.app.state.gateway_reconciler = _Stub(None)
    stub.release.set()
    assert _call(w, "admin", "POST", f"/api/account/gateways/{gid}/reconcile").status_code == 202
    assert _wait_status(w, gid, "busy")["runs"] is None

    class _Boom:
        def run_now(self, gateway_id):
            raise RuntimeError("postgresql://user:" + SECRET + "@db")
    w.app.state.gateway_reconciler = _Boom()
    assert _call(w, "admin", "POST", f"/api/account/gateways/{gid}/reconcile").status_code == 202
    assert _wait_status(w, gid, "failed")["error"] == "reconcile_failed"
    w.app.state.gateway_reconciler = None
    r = _call(w, "admin", "POST", f"/api/account/gateways/{gid}/reconcile")
    assert (r.status_code, r.json()) == (503, {"error": "reconcile_unavailable"})
    assert all(SECRET not in t for t in w.seen)


def test_reconcile_checks_the_gateway_then_the_runner_then_a_direction(w):
    w.app.state.gateway_reconciler = None
    r = _call(w, "admin", "POST", f"/api/account/gateways/gw_{'1' * 16}/reconcile")
    assert (r.status_code, r.json()) == (404, {"error": "no such gateway"})
    idle = _create(w)  # neither outbound nor inbound
    r = _call(w, "admin", "POST", f"/api/account/gateways/{idle}/reconcile")
    assert (r.status_code, r.json()) == (503, {"error": "reconcile_unavailable"})
    stub = w.app.state.gateway_reconciler = _Stub()
    stub.release.set()
    r = _call(w, "admin", "POST", f"/api/account/gateways/{idle}/reconcile")
    assert (r.status_code, r.json()) == (409, {"error": "gateway_not_reconciled"})
    assert stub.calls == [] and _audit(w, "gateway_reconcile") == []
