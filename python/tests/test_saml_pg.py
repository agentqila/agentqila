"""SAML 2.0 SP-initiated single sign-on (identity hardening) on a scratch Postgres database, against a generated IdP
(tests/mock_saml.py: its own RSA key, lxml-canonicalised signatures). Round trip, the admin API (metadata import,
settings, MFA-claim policy), and every refusal: unsigned, wrong certificate, tampered, signature wrapping, wrong
audience / destination / recipient / request id, expired, replayed, DOCTYPE, IdP-initiated, wrong relay state."""
from __future__ import annotations

import re
import time
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")
pytest.importorskip("cryptography")
pytest.importorskip("lxml")

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import workspace_store as ws  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.scope import ACCOUNT, GLOBAL, ROUTE_SCOPES  # noqa: E402
from _dash import auth, local_client, make_user, remote_client  # noqa: E402
from mock_saml import EMAIL, MFA_CTX, MockSAML, new_key, relay_state, request_id  # noqa: E402

BASE = "http://dash.example:8741"
SP = BASE + "/auth/saml/metadata"
ACS = BASE + "/auth/saml/acs"
ADMIN = "/api/account/identity"


@pytest.fixture
def s(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_saml") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        admin, viewer = make_user(app, "admin"), make_user(app, "viewer")
        with psycopg.connect(dsn) as c:
            ws.mirror_users(c, [(admin.name, "admin", True), (viewer.name, "viewer", True)], complete=False)
            c.commit()
        idp = MockSAML()
        sx = SimpleNamespace(app=app, dsn=dsn, admin=admin, viewer=viewer, c=remote_client(app), idp=idp)
        yield sx


def _db(s, sql, params=()):
    import psycopg
    with psycopg.connect(s.dsn) as c:
        cur = c.execute(sql, params)
        rows = cur.fetchall() if cur.description else None
        c.commit()
        return rows


def _configure(s, enable=True, **extra):
    h = auth(s.admin.token)
    r = s.c.post(f"{ADMIN}/saml/metadata", json={"xml": s.idp.metadata()}, headers=h)
    assert r.status_code == 200, r.text
    if enable:
        r = s.c.put(f"{ADMIN}/saml", json={"saml_enabled": True, **extra}, headers=h)
        assert r.status_code == 200, r.text
    return r


def _cookie(resp, name="cc_saml"):
    for line in resp.headers.get_list("set-cookie"):
        m = re.match(rf"{name}=([^;]*)", line)
        if m and m.group(1) not in ("", '""'):
            return m.group(1)
    return None


def _start(s):
    r = s.c.get("/auth/saml/start", follow_redirects=False)
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    assert loc.startswith(s.idp.sso_url + "?SAMLRequest=")
    return SimpleNamespace(loc=loc, rid=request_id(loc), relay=relay_state(loc), cookie=_cookie(r), resp=r)


def _post(s, st, xml, *, relay=None, cookie=True):
    headers = {"cookie": f"cc_saml={st.cookie}"} if cookie and st.cookie else {}
    return s.c.post("/auth/saml/acs", data={"SAMLResponse": s.idp.post_value(xml),
                                            "RelayState": st.relay if relay is None else relay},
                    headers=headers, follow_redirects=False)


def _signin(s, **opts):
    st = _start(s)
    xml = s.idp.response(st.rid, SP, ACS, **opts)
    return _post(s, st, xml), st, xml


def _refused(r, reason):
    assert r.status_code == 400, (r.status_code, r.text[:200])
    assert f"<code>{reason}</code>" in r.text, r.text


def _count(s, sql="SELECT count(*) FROM cc_principals WHERE kind = 'user' AND source = 'entra'"):
    return _db(s, sql)[0][0]


# ── configuration ───────────────────────────────────────────────────────────────────────────────────────────────

def test_metadata_import_fills_the_settings_and_sp_metadata_is_served(s):
    h = auth(s.admin.token)
    assert s.c.get("/api/auth/saml").json()["enabled"] is False
    assert s.c.get("/auth/saml/start", follow_redirects=False).status_code == 404  # not configured: no flow
    r = s.c.post(f"{ADMIN}/saml/metadata", json={"xml": s.idp.metadata(wants_signed=True)}, headers=h)
    assert r.status_code == 200, r.text
    st = r.json()["settings"]
    assert st["idp_entity_id"] == s.idp.entity_id and st["sso_url"] == s.idp.sso_url and st["idp_certs"] == [s.idp.cert]
    assert st["acs_url"] == ACS and st["effective_sp_entity_id"] == SP and st["saml_enabled"] is False
    assert r.json()["warnings"] and "signed AuthnRequests" in r.json()["warnings"][0]
    md = s.c.get("/auth/saml/metadata")
    assert md.status_code == 200 and "samlmetadata+xml" in md.headers["content-type"]
    assert f'entityID="{SP}"' in md.text and f'Location="{ACS}"' in md.text
    # bad metadata and bad settings are refused with a reason, nothing is stored
    for xml in ("<a/>", "<!DOCTYPE a><a/>", "not xml"):
        assert s.c.post(f"{ADMIN}/saml/metadata", json={"xml": xml}, headers=h).status_code == 400
    assert s.c.put(f"{ADMIN}/saml", json={"idp_certs": ["bm90IGEgY2VydA=="]}, headers=h).status_code == 400
    assert s.c.put(f"{ADMIN}/saml", json={"sso_url": "http://idp.example.com/sso"}, headers=h).status_code == 400
    assert s.c.put(f"{ADMIN}/saml", json={"bogus": 1}, headers=h).status_code == 400


def test_enabling_needs_a_complete_config_and_a_break_glass_admin(s):
    h = auth(s.admin.token)
    r = s.c.put(f"{ADMIN}/saml", json={"saml_enabled": True}, headers=h)
    assert r.status_code == 400 and "saml_incomplete" in r.text
    _configure(s, enable=False)
    r = s.c.put(f"{ADMIN}/saml", json={"saml_enabled": True}, headers=h)
    assert r.status_code == 200 and r.json()["settings"]["saml_enabled"] is True
    assert _db(s, "SELECT count(*) FROM cc_break_glass")[0][0] >= 1
    assert s.c.get("/api/auth/saml").json() == {"enabled": True, "provider_name": "entra"}
    assert _db(s, "SELECT count(*) FROM cc_audit_log WHERE action = 'saml_settings_update'")[0][0] >= 1


def test_admin_routes_are_org_admin_only_and_registered_in_both_tables(s):
    v = auth(s.viewer.token)
    for method, path in (("get", f"{ADMIN}/saml"), ("put", f"{ADMIN}/saml"), ("post", f"{ADMIN}/saml/metadata"),
                         ("get", f"{ADMIN}/sso-policy"), ("put", f"{ADMIN}/sso-policy")):
        r = getattr(s.c, method)(path, headers=v, **({} if method == "get" else {"json": {}}))
        assert r.status_code == 403, (method, path)
        assert getattr(s.c, method)(path, **({} if method == "get" else {"json": {}})).status_code == 401
    for k, perm in {("GET", "/auth/saml/start"): "public", ("POST", "/auth/saml/acs"): "public",
                    ("GET", "/auth/saml/metadata"): "public", ("GET", "/api/auth/saml"): "public",
                    ("GET", ADMIN + "/saml"): "config", ("PUT", ADMIN + "/saml"): "config",
                    ("POST", ADMIN + "/saml/metadata"): "config", ("GET", ADMIN + "/sso-policy"): "config",
                    ("PUT", ADMIN + "/sso-policy"): "config"}.items():
        assert ROUTE_PERMISSIONS[k] == perm, k
        assert ROUTE_SCOPES[k] == (ACCOUNT if k[1].startswith(ADMIN) else GLOBAL), k


def test_local_mode_answers_404_everywhere(monkeypatch):
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    app = server.create_app("")
    c = local_client(app)
    a = make_user(app, "admin")
    assert c.get("/auth/saml/start", follow_redirects=False).status_code == 404
    assert c.post("/auth/saml/acs", data={"SAMLResponse": "x"}).status_code == 404
    assert c.get("/auth/saml/metadata").status_code == 404
    assert c.get("/api/auth/saml").status_code == 404
    assert c.get(f"{ADMIN}/saml", headers=auth(a.token)).status_code == 404
    assert c.get(f"{ADMIN}/workload-mappings", headers=auth(a.token)).status_code == 404


# ── the round trip ──────────────────────────────────────────────────────────────────────────────────────────────

def test_start_redirects_with_a_request_and_a_signed_none_samesite_cookie(s):
    _configure(s)
    st = _start(s)
    assert st.rid.startswith("_") and st.relay
    setc = [x for x in st.resp.headers.get_list("set-cookie") if x.startswith("cc_saml=")][0].lower()
    assert "httponly" in setc and "secure" in setc and "samesite=none" in setc and "path=/auth/saml" in setc
    assert "max-age=600" in setc
    assert _start(s).rid != st.rid  # a new request id every time


@pytest.mark.parametrize("sign", ["assertion", "response", "both"])
def test_round_trip_signs_the_person_in(s, sign):
    _configure(s, subject_attr="http://schemas.microsoft.com/identity/claims/objectidentifier")
    r, st, xml = _signin(s, sign=sign, name_id="user-1")
    assert r.status_code == 303 and r.headers["location"].startswith("/#/sso?code="), r.text[:300]
    code = r.headers["location"].split("code=", 1)[1]
    ex = s.c.post("/api/auth/oidc/exchange", json={"code": code})
    assert ex.status_code == 200, ex.text
    body = ex.json()
    assert body["role"] == "viewer" and body["token"]
    row = _db(s, "SELECT source, external_id, kind FROM cc_principals WHERE principal_id = %s", (body["username"],))
    assert row == [("entra", "oid-0001", "user")]  # keyed by the configured object id, not by name or email
    assert _db(s, "SELECT email FROM cc_idp_user_attrs WHERE principal_id = %s", (body["username"],))[0][0] == EMAIL
    assert s.c.get("/api/auth/me", headers=auth(body["token"])).json()["username"] == body["username"]
    audit = _db(s, "SELECT actor, detail FROM cc_audit_log WHERE action = 'sso_login'")
    assert audit and "protocol=saml" in audit[-1][1]
    for secret in (s.idp.post_value(xml), body["token"], code):
        assert secret not in repr(_db(s, "SELECT detail FROM cc_audit_log"))


def test_second_sign_in_reuses_the_principal_and_name_id_is_the_key_without_subject_attr(s):
    _configure(s)
    for _ in range(2):
        r, _, _ = _signin(s, name_id="stable-name-id", assertion_id="_a" + str(time.time_ns()))
        assert r.status_code == 303
    assert _count(s) == 1
    assert _db(s, "SELECT external_id FROM cc_principals WHERE kind = 'user' AND source = 'entra'")[0][0] == "stable-name-id"


# ── refusals ────────────────────────────────────────────────────────────────────────────────────────────────────

def test_unsigned_is_refused(s):
    _configure(s)
    r, _, _ = _signin(s, sign="none")
    _refused(r, "unsigned")
    assert _count(s) == 0


def test_signed_by_another_key_is_refused(s):
    _configure(s)
    r, _, _ = _signin(s, key=new_key())
    _refused(r, "bad_signature")


def test_tampered_assertion_is_refused(s):
    _configure(s)
    st = _start(s)
    xml = s.idp.response(st.rid, SP, ACS, name_id="victim-1").replace("victim-1", "admin-1")
    _refused(_post(s, st, xml), "digest_mismatch")


def test_signature_wrapping_is_refused(s):
    _configure(s)
    st = _start(s)
    xml = s.idp.response(st.rid, SP, ACS, name_id="victim-1")
    evil = (f'<saml:Assertion xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="_evil" Version="2.0">'
            f'<saml:Issuer>{s.idp.entity_id}</saml:Issuer><saml:Subject><saml:NameID>admin-1</saml:NameID>'
            f'</saml:Subject></saml:Assertion>')
    _refused(_post(s, st, xml.replace("</samlp:Response>", evil + "</samlp:Response>")), "multiple_assertions")
    st = _start(s)
    xml = s.idp.response(st.rid, SP, ACS, name_id="victim-1")
    i = xml.index("<saml:Assertion ")
    _refused(_post(s, st, xml[:i] + evil + xml[i:]), "multiple_assertions")
    assert _count(s) == 0


def test_wrong_audience_destination_recipient_and_issuer(s):
    _configure(s)
    for opts, reason in (({"audience": "https://other.example.com/"}, "wrong_audience"),
                         ({"destination": "https://evil.example.com/acs"}, "wrong_destination"),
                         ({"recipient": "https://evil.example.com/acs"}, "bad_confirmation"),
                         ({"issuer": "https://evil.example.com/"}, "wrong_issuer")):
        r, _, _ = _signin(s, **opts)
        _refused(r, reason)


def test_expired_and_not_yet_valid(s):
    _configure(s)
    r, _, _ = _signin(s, issued=time.time() - 3600)
    _refused(r, "expired")
    r, _, _ = _signin(s, issued=time.time() + 3600)
    _refused(r, "not_yet_valid")
    r, _, _ = _signin(s, lifetime=86400)
    _refused(r, "assertion_too_long")
    assert _count(s) == 0


def test_response_for_another_request_is_refused(s):
    _configure(s)
    st = _start(s)
    xml = s.idp.response("_some_other_request", SP, ACS)
    _refused(_post(s, st, xml), "wrong_in_response_to")


def test_unsolicited_idp_initiated_and_forged_relay_state_are_refused(s):
    _configure(s)
    st = _start(s)
    xml = s.idp.response(st.rid, SP, ACS)
    _refused(_post(s, st, xml, cookie=False), "state_mismatch")  # no cookie: IdP-initiated or a login-CSRF post
    _refused(_post(s, st, xml, relay="forged-relay-state"), "state_mismatch")
    _refused(_post(s, SimpleNamespace(cookie="e30.deadbeef", relay=st.relay), xml), "state_mismatch")
    assert _count(s) == 0
    # the genuine post still works afterwards
    assert _post(s, st, xml).status_code == 303


def test_replay_of_an_accepted_assertion_is_refused(s):
    _configure(s)
    st = _start(s)
    xml = s.idp.response(st.rid, SP, ACS)
    assert _post(s, st, xml).status_code == 303
    _refused(_post(s, st, xml), "assertion_replayed")  # same cookie, same response: a replay
    assert _db(s, "SELECT count(*) FROM cc_single_use")[0][0] == 1


def test_doctype_and_entities_are_refused(s):
    _configure(s)
    st = _start(s)
    xml = s.idp.response(st.rid, SP, ACS)
    _refused(_post(s, st, '<!DOCTYPE r [<!ENTITY x "y">]>' + xml), "forbidden_xml")
    _refused(_post(s, st, xml.replace("user-1", "&x;")), "forbidden_xml")


def test_failed_status_and_garbage_are_refused(s):
    _configure(s)
    r, _, _ = _signin(s, status="urn:oasis:names:tc:SAML:2.0:status:Responder")
    _refused(r, "status_not_success")
    st = _start(s)
    r = s.c.post("/auth/saml/acs", data={"SAMLResponse": "!!!not-base64", "RelayState": st.relay},
                 headers={"cookie": f"cc_saml={st.cookie}"}, follow_redirects=False)
    _refused(r, "malformed")
    r = s.c.post("/auth/saml/acs", json={"SAMLResponse": "x"}, follow_redirects=False)  # not a form
    assert r.status_code == 400


def test_failures_are_audited_without_the_response(s):
    _configure(s)
    _signin(s, sign="none")
    rows = _db(s, "SELECT detail FROM cc_audit_log WHERE action = 'sso_failed'")
    assert rows and "protocol=saml reason=unsigned" in rows[0][0]


# ── policy: MFA asserted by the IdP; password sign-in under SAML ───────────────────────────────────────────────

def test_require_mfa_claim_policy_applies_to_saml(s):
    _configure(s)
    h = auth(s.admin.token)
    assert s.c.get(f"{ADMIN}/sso-policy", headers=h).json()["require_mfa_claim"] is False
    assert s.c.put(f"{ADMIN}/sso-policy", json={"require_mfa_claim": "yes"}, headers=h).status_code == 400
    assert s.c.put(f"{ADMIN}/sso-policy", json={"require_mfa_claim": True}, headers=h).json()["require_mfa_claim"] is True
    r, _, _ = _signin(s, ctx="urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport")
    _refused(r, "mfa_not_asserted")
    assert _count(s) == 0
    r, _, _ = _signin(s, ctx=MFA_CTX, assertion_id="_mfa1")
    assert r.status_code == 303
    assert s.c.put(f"{ADMIN}/sso-policy", json={"require_mfa_claim": False}, headers=h).json()["require_mfa_claim"] is False
    r, _, _ = _signin(s, assertion_id="_pwd1")
    assert r.status_code == 303


def test_password_sign_in_is_break_glass_only_once_saml_is_on(s):
    r = s.c.post("/api/auth/login", json={"username": s.viewer.name, "password": s.viewer.password})
    assert r.status_code == 200  # SAML off: passwords work
    _configure(s)
    r = s.c.post("/api/auth/login", json={"username": s.viewer.name, "password": s.viewer.password})
    assert r.status_code == 401  # on: only break-glass accounts
    r = s.c.post("/api/auth/login", json={"username": s.admin.name, "password": s.admin.password})
    assert r.status_code == 200  # the admin was marked break-glass when SAML was enabled
