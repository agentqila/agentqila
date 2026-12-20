"""Service principals with OAuth client credentials (C3 R3, Task 6) on a scratch Postgres database (never ccdb): the
Account console API (create shows the secret once, list never does, revoke withdraws), `POST /oauth/token`
(client_credentials in the form body or HTTP Basic; RFC 6749 errors; failures rate-limited per client address) and the
proxy accepting the 15-minute `sp_access` token it issues. Local mode answers 404."""
from __future__ import annotations

import base64
import logging
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

import proxy_session as ps  # noqa: E402
from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import idp_store as ids  # noqa: E402
from context_compiler import workspace_store as ws  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.scope import ACCOUNT, GLOBAL, ROUTE_SCOPES  # noqa: E402
from _dash import auth, local_client, make_user, remote_client  # noqa: E402
# The proxy side reuses the identify-step fixtures (module database, resolver, fake upstream).
from test_proxy_workspace_tokens import (SESSION_HEADER, _headers, _payload, _withdraw_and_ack,  # noqa: E402,F401
                                         db, proxy, shared)

SP_ROUTES = [("POST", "/api/account/identity/service-principals"), ("GET", "/api/account/identity/service-principals"),
             ("DELETE", "/api/account/identity/service-principals/{client_id}")]
TOKEN = "/oauth/token"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def _mirror(dsn, users):
    import psycopg
    with psycopg.connect(dsn) as c:
        ws.mirror_users(c, users, complete=False)
        c.commit()


@pytest.fixture
def s(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_sp") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        admin, viewer = make_user(app, "admin"), make_user(app, "viewer")
        _mirror(dsn, [(admin.name, "admin", True), (viewer.name, "viewer", True)])
        yield SimpleNamespace(app=app, dsn=dsn, admin=admin, viewer=viewer, c=remote_client(app))


def _db(dsn, sql, params=()):
    import psycopg
    with psycopg.connect(dsn) as c:
        cur = c.execute(sql, params)
        rows = cur.fetchall() if cur.description else None
        c.commit()
        return rows


def _mk(dsn, name="ci-bot", member_of=("ws_default",)):
    """A service principal (direct store call) that is a member of each workspace."""
    import psycopg
    with psycopg.connect(dsn) as c:
        sp = ids.create_service_principal(c, name, "alice")
        for w in member_of:
            ws.set_member(c, w, sp["principal_id"], "user", "alice")
        c.commit()
    return sp


def _form(sp, workspace="ws_default", **over):
    f = {"grant_type": "client_credentials", "client_id": sp["client_id"], "client_secret": sp["client_secret"],
         "workspace": workspace}
    f.update(over)
    return {k: v for k, v in f.items() if v is not None}


def _post(c, data, headers=None):
    return c.post(TOKEN, data=data, headers=headers)


def _basic(cid, secret):
    raw = f"{quote(cid, safe='')}:{quote(secret, safe='')}".encode()
    return {"Authorization": "Basic " + base64.b64encode(raw).decode()}


# -- Account console API ------------------------------------------------------------------------------------------

def test_create_shows_the_secret_once_and_list_never_does(s):
    h = auth(s.admin.token)
    r = s.c.post("/api/account/identity/service-principals", json={"name": "ci-bot"}, headers=h)
    assert r.status_code == 200, r.text
    sp = r.json()
    assert set(sp) == {"principal_id", "client_id", "client_secret"} and sp["client_id"].startswith("ccsp_")
    listing = s.c.get("/api/account/identity/service-principals", headers=h)
    assert listing.status_code == 200
    row = next(x for x in listing.json()["service_principals"] if x["client_id"] == sp["client_id"])
    assert row["name"] == "ci-bot" and row["principal_id"] == sp["principal_id"] and row["status"] == "active"
    assert row["revoked_at"] is None
    assert sp["client_secret"] not in listing.text and "hash" not in listing.text.lower()
    audit = _db(s.dsn, "SELECT actor, resource_id, detail FROM cc_audit_log WHERE action = 'service_principal_create'")
    assert audit and all(sp["client_secret"] not in " ".join(map(str, a)) for a in audit)


def test_a_service_principal_names_an_accountable_user(s):
    """owner_principal_id: given at creation or set later; Rust decides who may be named (an active user)."""
    h = auth(s.admin.token)
    base = "/api/account/identity/service-principals"
    made = s.c.post(base, json={"name": "ci-bot", "owner_principal_id": s.admin.name}, headers=h)
    assert made.status_code == 200, made.text
    pid = made.json()["principal_id"]
    row = lambda: next(x for x in s.c.get(base, headers=h).json()["service_principals"] if x["principal_id"] == pid)  # noqa: E731
    assert row()["owner_principal_id"] == s.admin.name and row()["owner_chip"]["state"] == "owned"
    # unowned until named; a refusal (unknown, not a user) is a 400 and changes nothing
    other = s.c.post(base, json={"name": "cron"}, headers=h).json()["principal_id"]
    assert next(x for x in s.c.get(base, headers=h).json()["service_principals"] if x["principal_id"] == other)["owner_chip"]["label"] == "Unowned"
    assert s.c.post(base, json={"name": "bad", "owner_principal_id": "nobody-here"}, headers=h).status_code == 400
    assert s.c.put(f"{base}/{other}/owner", json={"owner_principal_id": other}, headers=h).status_code == 400  # a service account cannot own
    r = s.c.put(f"{base}/{other}/owner", json={"owner_principal_id": s.viewer.name}, headers=h)
    assert r.status_code == 200, r.text
    assert s.c.put(f"{base}/{pid}/owner", json={"owner_principal_id": None}, headers=h).json()["owner_principal_id"] is None
    assert row()["owner_chip"]["state"] == "unowned"
    assert s.c.put(f"{base}/sp_missing/owner", json={"owner_principal_id": ""}, headers=h).status_code == 404
    assert s.c.put(f"{base}/{pid}/owner", json={"owner_principal_id": s.admin.name}, headers=auth(s.viewer.token)).status_code == 403


def test_create_validates_and_only_org_admins_may(s):
    h = auth(s.admin.token)
    for body in ({}, {"name": ""}, {"name": 5}, {"name": "x" * 500}):
        assert s.c.post("/api/account/identity/service-principals", json=body, headers=h).status_code == 400, body
    v = auth(s.viewer.token)
    assert s.c.post("/api/account/identity/service-principals", json={"name": "x"}, headers=v).status_code == 403
    assert s.c.get("/api/account/identity/service-principals", headers=v).status_code == 403
    assert s.c.delete("/api/account/identity/service-principals/ccsp_" + "0" * 16, headers=v).status_code == 403
    assert s.c.get("/api/account/identity/service-principals").status_code == 401


def test_revoke_refuses_the_credential_and_live_tokens_and_audits(s):
    sp = _mk(s.dsn)
    tok = _post(s.c, _form(sp)).json()["access_token"]
    h = auth(s.admin.token)
    r = s.c.delete("/api/account/identity/service-principals/" + sp["client_id"], headers=h)
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["replicas"] is not None
    assert r.json()["replicas"]["pending"] == 0  # the replica wait ran (no proxy replicas in this test)
    assert _db(s.dsn, "SELECT revoked_at IS NOT NULL FROM cc_workspace_tokens WHERE token_id = %s",
               (tok[5:21],)) == [(True,)]
    rr = _post(s.c, _form(sp))
    assert rr.status_code == 401 and rr.json()["error"] == "invalid_client"
    assert s.c.delete("/api/account/identity/service-principals/" + sp["client_id"], headers=h).status_code == 404
    assert s.c.delete("/api/account/identity/service-principals/not-a-client", headers=h).status_code == 404
    listing = s.c.get("/api/account/identity/service-principals", headers=h).json()["service_principals"]
    assert next(x for x in listing if x["client_id"] == sp["client_id"])["revoked_at"] is not None
    assert _db(s.dsn, "SELECT 1 FROM cc_audit_log WHERE action = 'service_principal_revoke' AND resource_id = %s",
               (sp["client_id"],))


def test_routes_are_in_both_tables(s):
    from fastapi.routing import APIRoute
    served = {(m, r.path) for r in s.app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}
              if r.path.startswith("/api/account/identity/")}
    assert set(SP_ROUTES) <= served and len(served) >= 3
    for r in served:
        # the automatic-identity mapping routes are GLOBAL on purpose: the handler decides (an org admin, or a department
        # admin inside their own department), so the scope guard does not narrow them to the Account console
        want = GLOBAL if r[1].startswith("/api/account/identity/auto/mappings") else ACCOUNT
        assert ROUTE_SCOPES[r] == want and ROUTE_PERMISSIONS[r] in ("users", "config", "read" if want == GLOBAL else "users"), r
    assert ROUTE_SCOPES[("POST", TOKEN)] == GLOBAL and ROUTE_PERMISSIONS[("POST", TOKEN)] == "public"


# -- POST /oauth/token --------------------------------------------------------------------------------------------

def test_token_is_issued_for_a_member_in_form_and_basic_forms(s):
    sp = _mk(s.dsn)
    r = _post(s.c, _form(sp))
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"access_token", "token_type", "expires_in"}
    assert body["token_type"] == "Bearer" and body["expires_in"] == 900 and body["access_token"].startswith("ccwt_")
    assert r.headers["cache-control"] == "no-store" and r.headers["pragma"] == "no-cache"
    row = _db(s.dsn, """SELECT kind, principal_id, workspace_id, revoked_at IS NULL,
                        EXTRACT(EPOCH FROM expires_at - NOW()) FROM cc_workspace_tokens WHERE token_id = %s""",
              (body["access_token"][5:21],))[0]
    assert row[:4] == ("sp_access", sp["principal_id"], "ws_default", True) and 800 < float(row[4]) <= 900
    # HTTP Basic (RFC 6749 2.3.1), credentials form-urlencoded before base64
    r2 = _post(s.c, {"grant_type": "client_credentials", "workspace": "ws_default"},
               _basic(sp["client_id"], sp["client_secret"]))
    assert r2.status_code == 200 and r2.json()["access_token"] != body["access_token"]
    assert _db(s.dsn, "SELECT 1 FROM cc_audit_log WHERE action = 'oauth_token_issued' AND resource_id = 'ws_default'")


def test_both_credential_forms_at_once_are_refused(s):
    sp = _mk(s.dsn)
    r = _post(s.c, _form(sp), _basic(sp["client_id"], sp["client_secret"]))
    assert r.status_code == 400 and r.json()["error"] == "invalid_request"
    assert _db(s.dsn, "SELECT COUNT(*) FROM cc_workspace_tokens WHERE kind = 'sp_access'") == [(0,)]


def test_request_errors(s):
    sp = _mk(s.dsn)
    cases = [
        (_form(sp, grant_type=None), 400, "invalid_request"),
        (_form(sp, grant_type="password"), 400, "unsupported_grant_type"),
        (_form(sp, workspace=None), 400, "invalid_request"),
        (_form(sp, workspace=""), 400, "invalid_request"),
        (_form(sp, client_secret=None), 401, "invalid_client"),
        (_form(sp, client_id=None), 401, "invalid_client"),
        (_form(sp, client_secret="wrong"), 401, "invalid_client"),
        (_form(sp, client_id="ccsp_" + "0" * 16), 401, "invalid_client"),
        (_form(sp, workspace="ws_nope"), 400, "unauthorized_client"),
    ]
    for data, status, err in cases:
        r = _post(s.c, data)
        assert (r.status_code, r.json().get("error")) == (status, err), (data, r.text)
        assert "access_token" not in r.json()
    r = s.c.post(TOKEN, content="grant_type=client_credentials&grant_type=client_credentials&workspace=ws_default",
                 headers=FORM)
    assert r.status_code == 400 and r.json()["error"] == "invalid_request"
    r = s.c.post(TOKEN, json=_form(sp))
    assert r.status_code == 400 and r.json()["error"] == "invalid_request"
    r = s.c.post(TOKEN, content=b"a=" + b"b" * 70000, headers=FORM)
    assert r.status_code == 413
    r = _post(s.c, {"grant_type": "client_credentials", "workspace": "ws_default"},
              {"Authorization": "Basic !!!notbase64"})
    assert r.status_code == 401 and r.json()["error"] == "invalid_client"
    assert r.headers.get("www-authenticate", "").lower().startswith("basic")


def test_not_a_member_is_unauthorized_client_and_unknown_workspace_looks_the_same(s):
    import psycopg
    with psycopg.connect(s.dsn) as c:
        other = ws.create_workspace(c, "Other", "", [], None, [], [], False, "alice")
        c.commit()
    sp = _mk(s.dsn, member_of=(other,))
    r = _post(s.c, _form(sp, workspace="ws_default"))
    assert r.status_code == 400 and r.json()["error"] == "unauthorized_client"
    assert _post(s.c, _form(sp, workspace=other)).status_code == 200
    assert _post(s.c, _form(sp, workspace="ws_nope")).json() == r.json()


def test_a_disabled_service_principal_gets_invalid_client_and_loses_its_tokens(s):
    import psycopg
    sp = _mk(s.dsn)
    tok = _post(s.c, _form(sp)).json()["access_token"]
    with psycopg.connect(s.dsn) as c:
        assert ids.set_principal_active(c, sp["principal_id"], False, "alice")
        c.commit()
    # Task 3 carry-over: disabling a principal revokes its sp_access tokens too
    assert _db(s.dsn, "SELECT revoked_at IS NOT NULL, revoke_reason FROM cc_workspace_tokens WHERE token_id = %s",
               (tok[5:21],)) == [(True, "disabled")]
    # the credential row survives a disable, so the endpoint itself must refuse
    assert _db(s.dsn, "SELECT revoked_at IS NULL FROM cc_service_credentials WHERE client_id = %s",
               (sp["client_id"],)) == [(True,)]
    r = _post(s.c, _form(sp))
    assert r.status_code == 401 and r.json()["error"] == "invalid_client"
    with psycopg.connect(s.dsn) as c:
        ids.set_principal_active(c, sp["principal_id"], True, "alice")
        c.commit()
    assert _post(s.c, _form(sp)).status_code == 200


def test_a_member_of_an_archived_workspace_gets_no_token(s):
    import psycopg
    with psycopg.connect(s.dsn) as c:
        other = ws.create_workspace(c, "Gone", "", [], None, [], [], False, "alice")
        c.commit()
    sp = _mk(s.dsn, member_of=(other,))
    assert _post(s.c, _form(sp, workspace=other)).status_code == 200
    _db(s.dsn, "UPDATE cc_workspaces SET status = 'archived' WHERE workspace_id = %s", (other,))
    before = _db(s.dsn, "SELECT COUNT(*) FROM cc_workspace_tokens WHERE kind = 'sp_access'")[0][0]
    r = _post(s.c, _form(sp, workspace=other))
    assert r.status_code == 400 and r.json()["error"] == "unauthorized_client" and "access_token" not in r.text
    assert _db(s.dsn, "SELECT COUNT(*) FROM cc_workspace_tokens WHERE kind = 'sp_access'")[0][0] == before


def test_only_the_live_token_cap_is_a_429(s):
    sp = _mk(s.dsn)
    for _ in range(ws.MAX_ACTIVE_TOKENS):
        assert _post(s.c, _form(sp)).status_code == 200
    r = _post(s.c, _form(sp))
    assert r.status_code == 429 and r.json()["error"] == "temporarily_unavailable"


def test_unknown_client_takes_the_same_secret_check_path(s, monkeypatch):
    from context_compiler import idp
    calls = []
    real = idp.secret_check
    monkeypatch.setattr(idp, "secret_check", lambda sec, h: calls.append(h) or real(sec, h))
    sp = _mk(s.dsn)
    assert _post(s.c, _form(sp, client_id="ccsp_" + "0" * 16)).status_code == 401
    assert _post(s.c, _form(sp, client_secret="wrong")).status_code == 401
    assert len(calls) == 2 and len(calls[0]) == 64


def test_failures_are_rate_limited_per_address_but_a_valid_credential_still_passes(s):
    sp = _mk(s.dsn)
    bad = _form(sp, client_secret="wrong")
    codes = [_post(s.c, bad).status_code for _ in range(22)]
    assert codes[:20] == [401] * 20 and codes[20] == 429 and codes[-1] == 429
    blocked = _post(s.c, bad)
    assert blocked.status_code == 429 and "access_token" not in blocked.text
    assert _post(s.c, _form(sp)).status_code == 200  # behind a reverse proxy everyone shares one address


def test_nothing_secret_is_logged_or_audited(s, caplog):
    caplog.set_level(logging.DEBUG)
    sp = _mk(s.dsn)
    r = _post(s.c, _form(sp)).json()
    _post(s.c, _form(sp, client_secret="wrong-secret-value"))
    _post(s.c, _form(sp, workspace="ws_nope"))
    audit = " ".join(" ".join(map(str, row)) for row in _db(
        s.dsn, "SELECT actor, action, resource_id, detail FROM cc_audit_log"))
    for secret in (sp["client_secret"], r["access_token"], "wrong-secret-value"):
        assert secret not in audit and secret not in caplog.text


def test_local_mode_answers_404(monkeypatch):
    with scratch_dsn("cc_sp_local") as dsn:
        monkeypatch.setenv("CC_INSTALL_MODE", "local")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        c = local_client(app)
        assert c.post(TOKEN, data={"grant_type": "client_credentials"}).status_code == 404
        h = auth(make_user(app, "admin").token)
        assert c.get("/api/account/identity/service-principals", headers=h).status_code == 404
        assert c.post("/api/account/identity/service-principals", json={"name": "x"}, headers=h).status_code == 404
        assert c.delete("/api/account/identity/service-principals/ccsp_" + "0" * 16, headers=h).status_code == 404


# -- the proxy accepts the access token ---------------------------------------------------------------------------

@pytest.fixture
def oauth(db, monkeypatch):
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return remote_client(server.create_app(db["dsn"]))


def test_the_proxy_attributes_a_request_to_the_service_principal(shared, oauth):
    s, sink, db = shared
    sp = _mk(db["dsn"], member_of=("ws_default", db["ws_b"]))
    tok = _post(oauth, _form(sp, workspace=db["ws_b"])).json()["access_token"]
    ps.Upstream.requests.clear()
    headers = {"Authorization": "Bearer " + tok, SESSION_HEADER: "7c1e0a52-3b9d-4f6a-8e21-9a0b1c2d3e4f"}
    assert s.post(_payload(), headers=headers)[0] == 200
    assert "ccwt_" not in str(ps.Upstream.requests)
    assert s.settle(1)
    (row,) = sink.run_workspaces
    assert (row["workspace"], row["principal"], row["credential"]) == (db["ws_b"], sp["principal_id"], tok[5:21])
    assert not row["unattributed"]


def test_an_expired_access_token_is_token_expired(shared, oauth):
    s, _, db = shared
    sp = _mk(db["dsn"])
    tok = _post(oauth, _form(sp)).json()["access_token"]
    _db(db["dsn"], "UPDATE cc_workspace_tokens SET expires_at = NOW() - INTERVAL '1 minute' WHERE token_id = %s",
        (tok[5:21],))
    status, body = s.post(_payload(), headers={"Authorization": "Bearer " + tok})
    assert status == 401 and "token_expired" in str(body)


def test_a_revoked_credential_refuses_its_tokens_after_the_ack(shared, oauth):
    s, _, db = shared
    sp = _mk(db["dsn"])
    tok = _post(oauth, _form(sp)).json()["access_token"]
    assert s.post(_payload(), headers={"Authorization": "Bearer " + tok})[0] == 200
    _withdraw_and_ack(db["dsn"], lambda c: ids.revoke_service_credential(c, sp["client_id"], "alice"))
    status, body = s.post(_payload(), headers={"Authorization": "Bearer " + tok})
    assert status == 401 and "token_revoked" in str(body)
    assert _post(oauth, _form(sp)).status_code == 401


def test_a_disabled_principal_is_refused_by_the_proxy_too(shared, oauth):
    s, _, db = shared
    sp = _mk(db["dsn"])
    tok = _post(oauth, _form(sp)).json()["access_token"]
    _withdraw_and_ack(db["dsn"], lambda c: ids.set_principal_active(c, sp["principal_id"], False, "alice"))
    assert s.post(_payload(), headers={"Authorization": "Bearer " + tok})[0] == 401
