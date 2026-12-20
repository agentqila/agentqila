"""OIDC single sign-on (C3 R3, Task 5) on a scratch Postgres database, against the local mock provider
(tests/mock_oidc.py): authorization code + PKCE, state and nonce, the one-time exchange code, just-in-time principals,
org-role mapping, break-glass enforcement on password sign-in, and local mode answering 404."""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")
pytest.importorskip("cryptography")

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import idp_store as ids  # noqa: E402
from context_compiler import workspace_store as ws  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import COOKIE_NAME  # noqa: E402
from _dash import auth, local_client, make_user, remote_client  # noqa: E402
from mock_oidc import MockOIDC  # noqa: E402

USERS = [("alice", "admin", True), ("bob", "operator", True)]
SECRET_ENV = "CC_OIDC_TEST_CLIENT_SECRET"


def _prepare(dsn, mock, *, enabled=True):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        ids.put_settings(c, {"issuer": mock.issuer, "client_id": mock.client_id,
                             "client_secret_ref": "env:" + SECRET_ENV, "sso_enabled": enabled}, "alice",
                       admins=["alice"])
        c.commit()


@pytest.fixture
def mock():
    with MockOIDC() as m:
        yield m


@pytest.fixture
def s(monkeypatch, mock, tmp_path):
    with scratch_dsn("cc_oidc") as dsn:
        _prepare(dsn, mock)
        monkeypatch.setenv("CC_DASHBOARD_USERS_PATH", str(tmp_path / "users.json"))  # a fresh store per test
        monkeypatch.setenv(SECRET_ENV, mock.client_secret)
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        yield SimpleNamespace(app=app, dsn=dsn, mock=mock, c=remote_client(app))


def _db(s, sql, params=()):
    import psycopg
    with psycopg.connect(s.dsn) as c:
        cur = c.execute(sql, params)
        rows = cur.fetchall() if cur.description else None
        c.commit()
        return rows


def _to_provider(s):
    """Start sign-in: the redirect to the provider's authorization endpoint (the `cc_oidc` cookie is kept)."""
    r = s.c.get("/auth/oidc/start", follow_redirects=False)
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    assert loc.startswith(s.mock.issuer + "/authorize?")
    return loc


def _back_from_provider(s, authorize_url):
    """The provider's redirect back to the dashboard: the callback path with its query."""
    r = httpx.get(authorize_url, follow_redirects=False)
    assert r.status_code == 302, r.text
    back = urlsplit(r.headers["location"])
    assert back.path == "/auth/oidc/callback"
    return back.path + "?" + back.query


def _sign_in(s):
    """The whole round trip: `(callback response, exchange code or None)`."""
    cb = s.c.get(_back_from_provider(s, _to_provider(s)), follow_redirects=False)
    if cb.status_code != 302:
        return cb, None
    loc = cb.headers["location"]
    assert loc.startswith("/#/sso?code=")
    return cb, loc.split("code=", 1)[1]


def _exchange(s, code):
    return s.c.post("/api/auth/oidc/exchange", json={"code": code})


def _audit(s, action):
    return _db(s, "SELECT actor, resource_id, detail FROM cc_audit_log WHERE action = %s ORDER BY id", (action,))


# ── the round trip ──────────────────────────────────────────────────────────────────────────────────────────────

def test_start_redirects_with_pkce_state_nonce_and_a_signed_lax_cookie(s):
    loc = _to_provider(s)
    q = {k: v[0] for k, v in parse_qs(urlsplit(loc).query).items()}
    assert q["response_type"] == "code" and q["client_id"] == s.mock.client_id
    assert q["redirect_uri"] == "http://dash.example:8741/auth/oidc/callback"
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43
    assert q["state"] and q["nonce"] and q["state"] != q["nonce"]
    assert "openid" in q["scope"].split()
    r = s.c.get("/auth/oidc/start", follow_redirects=False)
    cookie = r.headers["set-cookie"].lower()
    assert "cc_oidc=" in cookie and "httponly" in cookie and "samesite=lax" in cookie and "max-age=600" in cookie


def test_full_round_trip_gives_a_working_session(s, caplog):
    caplog.set_level(logging.DEBUG)
    cb, code = _sign_in(s)
    assert code, cb.text
    r = _exchange(s, code)
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"token", "username", "role"} and body["role"] == "viewer"
    assert COOKIE_NAME + "=" in r.headers.get("set-cookie", "")  # the live-stream cookie, as for a password login
    me = s.c.get("/api/auth/me", headers=auth(body["token"]))
    assert me.status_code == 200 and me.json()["username"] == body["username"] and me.json()["role"] == "viewer"
    # JIT: keyed by (provider, oid), never by name or email
    row = _db(s, "SELECT kind, source, external_id, status FROM cc_principals WHERE principal_id = %s",
              (body["username"],))
    assert row == [("user", "entra", "oid-ada-0001", "active")]
    assert s.app.state.users.get_user(body["username"]) is not None
    # the exchange code is single use
    again = _exchange(s, code)
    assert again.status_code == 400 and "token" not in again.json()
    # audited, and no secret anywhere
    assert _audit(s, "sso_login")
    secrets_ = [s.mock.last_id_token, s.mock.client_secret, code]
    for actor, res, detail in _db(s, "SELECT actor, resource_id, detail FROM cc_audit_log"):
        for x in secrets_:
            assert x not in f"{actor} {res} {detail}"
    for x in secrets_:
        assert x not in caplog.text


def test_second_sign_in_reuses_the_principal(s):
    _, c1 = _sign_in(s)
    u1 = _exchange(s, c1).json()["username"]
    s.mock.claims = {**s.mock.claims, "name": "Ada K. Lovelace"}
    _, c2 = _sign_in(s)
    assert _exchange(s, c2).json()["username"] == u1
    assert _db(s, "SELECT COUNT(*) FROM cc_principals WHERE source = 'entra'")[0][0] == 1
    assert _db(s, "SELECT display_name FROM cc_principals WHERE principal_id = %s", (u1,))[0][0] == "Ada K. Lovelace"


def test_a_local_user_with_the_same_name_is_never_taken_over(s):
    s.mock.claims = {**s.mock.claims, "preferred_username": "alice"}  # alice is a local admin
    _, code = _sign_in(s)
    body = _exchange(s, code).json()
    assert body["username"] != "alice" and body["username"].startswith("alice.")
    assert body["role"] == "viewer"


def test_unknown_or_garbage_exchange_code_is_refused(s):
    for payload in ({"code": "nope"}, {"code": 5}, {}):
        r = s.c.post("/api/auth/oidc/exchange", json=payload)
        assert r.status_code == 400 and "token" not in r.json()


# ── failures ────────────────────────────────────────────────────────────────────────────────────────────────────

def _assert_failure(s, r, reason):
    assert r.status_code == 400, r.text
    assert "text/html" in r.headers["content-type"]
    assert reason in r.text and 'href="/"' in r.text
    if s.mock.last_id_token:
        assert s.mock.last_id_token not in r.text
    assert "location" not in r.headers
    assert any(reason in (d or "") for _a, _r, d in _audit(s, "sso_failed"))


def test_wrong_state_gives_no_session(s):
    back = _back_from_provider(s, _to_provider(s))
    q = parse_qs(urlsplit(back).query)
    r = s.c.get("/auth/oidc/callback", params={"code": q["code"][0], "state": "forged"}, follow_redirects=False)
    _assert_failure(s, r, "state_mismatch")
    assert s.mock.token_hits == 0  # the code was never redeemed


def test_missing_cookie_gives_no_session(s):
    back = _back_from_provider(s, _to_provider(s))
    s.c.cookies.clear()
    r = s.c.get(back, follow_redirects=False)
    _assert_failure(s, r, "state_mismatch")


@pytest.mark.parametrize("knob,reason", [
    ("tamper", "bad_signature"),
    ("aud", "wrong_audience"),
    ("nonce", "nonce_mismatch"),
])
def test_bad_tokens_render_the_failure_page_with_the_reason(s, knob, reason):
    if knob == "tamper":
        s.mock.tamper = True
    elif knob == "aud":
        s.mock.aud = "someone-else"
    else:
        s.mock.nonce = "not-the-nonce"
    r, code = _sign_in(s)
    assert code is None
    _assert_failure(s, r, reason)
    assert _db(s, "SELECT COUNT(*) FROM cc_principals WHERE source = 'entra'")[0][0] == 0


def test_provider_error_parameter_is_a_failure(s):
    _to_provider(s)
    r = s.c.get("/auth/oidc/callback", params={"error": "access_denied", "state": "x"}, follow_redirects=False)
    _assert_failure(s, r, "provider_error")


def test_key_rotation_refetches_the_jwks_once_then_succeeds(s):
    _, c1 = _sign_in(s)
    assert c1 and s.mock.jwks_hits == 1
    _, c2 = _sign_in(s)
    assert c2 and s.mock.jwks_hits == 1  # cached
    s.mock.rotate_key()
    _, c3 = _sign_in(s)
    assert c3 and s.mock.jwks_hits == 2
    assert _exchange(s, c3).status_code == 200


def test_a_disabled_principal_cannot_sign_in(s):
    _, code = _sign_in(s)
    uname = _exchange(s, code).json()["username"]
    _db(s, "UPDATE cc_principals SET status = 'disabled' WHERE principal_id = %s", (uname,))
    r, code = _sign_in(s)
    assert code is None
    _assert_failure(s, r, "account_disabled")
    assert _db(s, "SELECT status FROM cc_principals WHERE principal_id = %s", (uname,))[0][0] == "disabled"


# ── org-role mapping ────────────────────────────────────────────────────────────────────────────────────────────

def test_org_role_mapping_makes_the_user_an_admin(s):
    import psycopg
    with psycopg.connect(s.dsn) as c:  # provisioned by SCIM before the first sign-in
        pid = ids.upsert_idp_user(c, "entra", "oid-ada-0001", "ada", "Ada", None, True)
        gid = ws.create_group(c, "Platform admins", "alice")
        ws.add_group_member(c, gid, pid, "alice")
        ids.set_org_role_mapping(c, gid, "admin", "alice")
        c.commit()
    _, code = _sign_in(s)
    body = _exchange(s, code).json()
    assert body == {**body, "username": pid, "role": "admin"}
    me = s.c.get("/api/auth/me", headers=auth(body["token"])).json()
    assert me["role"] == "admin"
    assert s.app.state.users.get_user(pid).role == "admin"
    # the mapping goes away: the next sign-in demotes
    with psycopg.connect(s.dsn) as c:
        ids.remove_org_role_mapping(c, gid)
        c.commit()
    _, code = _sign_in(s)
    assert _exchange(s, code).json()["role"] == "viewer"
    assert s.app.state.users.get_user(pid).role == "viewer"


# ── /api/auth/sso ───────────────────────────────────────────────────────────────────────────────────────────────

def test_sso_status_is_public_and_carries_no_secret(s):
    r = s.c.get("/api/auth/sso")
    assert r.status_code == 200 and r.json() == {"enabled": True, "provider_name": "entra"}


def test_sso_off_start_is_404(s):
    _db(s, "UPDATE cc_idp_settings SET sso_enabled = FALSE")
    assert s.c.get("/auth/oidc/start", follow_redirects=False).status_code == 404
    assert s.c.get("/api/auth/sso").json() == {"enabled": False, "provider_name": "entra"}


# ── break-glass ─────────────────────────────────────────────────────────────────────────────────────────────────

def test_password_login_is_refused_for_a_non_break_glass_user_like_a_wrong_password(s):
    u = make_user(s.app, "operator")
    wrong = s.c.post("/api/auth/login", json={"username": u.name, "password": "definitely-wrong-pw"})
    right = s.c.post("/api/auth/login", json={"username": u.name, "password": u.password})
    assert wrong.status_code == right.status_code == 401
    assert wrong.content == right.content and right.json() == {"error": "Invalid credentials"}
    assert "set-cookie" not in right.headers
    rows = _audit(s, "password_login_refused_sso")
    assert rows and rows[-1][0] == u.name and u.password not in (rows[-1][2] or "")


def test_break_glass_admin_still_signs_in_and_is_audited(s):
    u = make_user(s.app, "admin")
    _db(s, "INSERT INTO cc_break_glass (username, created_by) VALUES (%s, 'test')", (u.name,))
    r = s.c.post("/api/auth/login", json={"username": u.name, "password": u.password})
    assert r.status_code == 200 and r.json()["username"] == u.name
    assert [a for a, _r, _d in _audit(s, "break_glass_login")] == [u.name]


def test_password_login_unchanged_when_sso_is_off(s):
    _db(s, "UPDATE cc_idp_settings SET sso_enabled = FALSE")
    u = make_user(s.app, "operator")
    r = s.c.post("/api/auth/login", json={"username": u.name, "password": u.password})
    assert r.status_code == 200
    assert not _audit(s, "break_glass_login")


def test_enabling_sso_marks_the_existing_admins_break_glass_the_first_time(mock):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_oidc") as dsn, psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        ids.put_settings(c, {"issuer": mock.issuer, "client_id": "x", "client_secret_ref": "env:CC_OIDC_X"}, "alice",
                         admins=["admin", "alice"])
        assert not ids.is_break_glass(c, "admin")  # not enabled yet
        ids.put_settings(c, {"sso_enabled": True}, "alice", admins=["admin", "alice"])
        assert ids.is_break_glass(c, "admin") and ids.is_break_glass(c, "alice")
        ids.set_break_glass(c, "alice", False, "admin")
        ids.put_settings(c, {"sso_enabled": False}, "alice", admins=["admin", "alice"])
        ids.put_settings(c, {"sso_enabled": True}, "alice", admins=["admin", "alice", "carol"])
        assert not ids.is_break_glass(c, "alice") and not ids.is_break_glass(c, "carol")  # only the first time


# ── local mode ──────────────────────────────────────────────────────────────────────────────────────────────────

def test_local_mode_answers_404_and_password_login_is_unchanged(monkeypatch, mock, tmp_path):
    with scratch_dsn("cc_oidc") as dsn:
        monkeypatch.setenv("CC_DASHBOARD_USERS_PATH", str(tmp_path / "users.json"))
        _prepare(dsn, mock)  # SSO is on in the database: local mode ignores it
        monkeypatch.setenv(SECRET_ENV, mock.client_secret)
        monkeypatch.setenv("CC_INSTALL_MODE", "local")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        c = local_client(app)
        assert c.get("/auth/oidc/start", follow_redirects=False).status_code == 404
        assert c.get("/auth/oidc/callback", params={"code": "x", "state": "y"},
                     follow_redirects=False).status_code == 404
        assert c.post("/api/auth/oidc/exchange", json={"code": "x"}).status_code == 404
        assert c.get("/api/auth/sso").status_code == 404
        u = make_user(app, "operator")
        r = c.post("/api/auth/login", json={"username": u.name, "password": u.password})
        assert r.status_code == 200
        assert mock.jwks_hits == 0 and mock.token_hits == 0


# ── fix round 1 ─────────────────────────────────────────────────────────────────────────────────────────────────

BIND = "cc_sso_bind"


def test_exchange_sets_a_strict_bind_cookie_and_the_normal_flow_works(s):
    cb, code = _sign_in(s)
    cookie = [h for h in cb.headers.get_list("set-cookie") if h.startswith(BIND + "=")]
    assert cookie, cb.headers.get_list("set-cookie")
    low = cookie[0].lower()
    assert "httponly" in low and "samesite=strict" in low and "path=/api/auth/oidc/exchange" in low
    assert "max-age=60" in low
    r = s.c.post("/api/auth/oidc/exchange", json={"code": code},
                 headers={"Origin": "http://dash.example:8741"})
    assert r.status_code == 200, r.text


def test_exchange_without_the_bind_cookie_is_refused_and_consumes_the_code(s):
    _, code = _sign_in(s)
    bind = s.c.cookies.get(BIND)
    assert bind
    s.c.cookies.clear()
    assert _exchange(s, code).status_code == 400
    s.c.cookies.set(BIND, bind, domain="dash.example", path="/api/auth/oidc/exchange")
    assert _exchange(s, code).status_code == 400  # consumed by the refused attempt


def test_exchange_with_another_browsers_bind_cookie_is_refused(s):
    _, planted = _sign_in(s)   # a code from one sign-in (say, the attacker's own) ...
    _, _own = _sign_in(s)      # ... redeemed by a browser holding the bind cookie of a different sign-in
    assert _exchange(s, planted).status_code == 400


def test_exchange_needs_json_and_a_same_origin(s):
    _, code = _sign_in(s)
    r = s.c.post("/api/auth/oidc/exchange", content=json.dumps({"code": code}),
                 headers={"Content-Type": "text/plain", "Origin": "https://evil.example"})
    assert r.status_code == 415
    _, code = _sign_in(s)
    r = s.c.post("/api/auth/oidc/exchange", content=json.dumps({"code": code}),
                 headers={"Content-Type": "text/plain"})
    assert r.status_code == 415
    _, code = _sign_in(s)
    r = s.c.post("/api/auth/oidc/exchange", json={"code": code}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    _, code = _sign_in(s)
    assert _exchange(s, code).status_code == 200  # no Origin header


def _scim_patch_active(s, pid, active):
    import psycopg
    with psycopg.connect(s.dsn) as c:
        tok = ids.create_scim_token(c, "alice")
        c.commit()
    r = s.c.patch(f"/scim/v2/Users/{pid}", headers={"Authorization": "Bearer " + tok,
                                                    "Content-Type": "application/scim+json"},
                  content=json.dumps({"schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                                      "Operations": [{"op": "replace", "path": "active", "value": active}]}))
    assert r.status_code == 200, r.text


def test_a_scim_disabled_user_stays_disabled_after_a_restart(s):
    _, code = _sign_in(s)
    pid = _exchange(s, code).json()["username"]
    _scim_patch_active(s, pid, False)
    assert s.app.state.users.get_user(pid).active is False  # belt and braces: the dashboard account too
    s.app.state.users.set_active(pid, True)  # even with the store saying active, a restart must not re-enable
    app2 = server.create_app(s.dsn)  # startup: mirror_users(complete=True)
    s2 = SimpleNamespace(app=app2, dsn=s.dsn, mock=s.mock, c=remote_client(app2))
    assert _db(s, "SELECT status FROM cc_principals WHERE principal_id = %s", (pid,))[0][0] == "disabled"
    r, code = _sign_in(s2)
    assert code is None
    _assert_failure(s2, r, "account_disabled")
    assert _db(s, "SELECT status FROM cc_principals WHERE principal_id = %s", (pid,))[0][0] == "disabled"


def test_scim_re_enable_reactivates_the_dashboard_account(s):
    _, code = _sign_in(s)
    pid = _exchange(s, code).json()["username"]
    _scim_patch_active(s, pid, False)
    _scim_patch_active(s, pid, True)
    assert s.app.state.users.get_user(pid).active is True
    _, code = _sign_in(s)
    assert _exchange(s, code).status_code == 200


def test_enabled_but_misconfigured_sso_still_restricts_password_login(s):
    _db(s, "UPDATE cc_idp_settings SET issuer = '', client_id = ''")
    u = make_user(s.app, "operator")
    r = s.c.post("/api/auth/login", json={"username": u.name, "password": u.password})
    assert r.status_code == 401 and r.json() == {"error": "Invalid credentials"}


def test_refused_password_logins_are_folded_like_failed_ones(s, monkeypatch):
    # The fold budget is per minute: pin the aggregator's clock so a slow runner that crosses a minute boundary during
    # the 8 attempts (each one hashes a password) cannot add a second window's rows and a summary row.
    from context_compiler.dashboard import access
    monkeypatch.setattr(access, "_now", lambda: 1_000_000.0)
    u = make_user(s.app, "operator")
    for _ in range(8):
        assert s.c.post("/api/auth/login", json={"username": u.name, "password": u.password}).status_code == 401
    assert 1 <= len(_audit(s, "password_login_refused_sso")) <= 5


def test_callback_with_sso_off_is_404_before_the_error_parameter(s):
    _db(s, "UPDATE cc_idp_settings SET sso_enabled = FALSE")
    r = s.c.get("/auth/oidc/callback", params={"error": "access_denied", "state": "x"}, follow_redirects=False)
    assert r.status_code == 404
    assert not _audit(s, "sso_failed")


def test_secret_ref_outside_the_rules_is_not_resolved(monkeypatch, tmp_path):
    from context_compiler import oidc_api
    monkeypatch.setenv("CC_METRICS_DSN", "postgresql://leak")
    monkeypatch.setenv("CC_OIDC_GOOD", "v1")
    monkeypatch.delenv("CC_OIDC_SECRETS_DIR", raising=False)
    assert oidc_api.resolve_secret("env:CC_OIDC_GOOD") == "v1"
    assert oidc_api.resolve_secret("env:CC_METRICS_DSN") is None
    assert oidc_api.resolve_secret("CC_OIDC_GOOD") is None  # bare names are not accepted
    d = tmp_path / "secrets"
    d.mkdir()
    (d / "client").write_text("v2\n")
    (tmp_path / "outside").write_text("nope")
    assert oidc_api.resolve_secret("file:" + str(d / "client")) is None  # no CC_OIDC_SECRETS_DIR
    monkeypatch.setenv("CC_OIDC_SECRETS_DIR", str(d))
    assert oidc_api.resolve_secret("file:" + str(d / "client")) == "v2"
    assert oidc_api.resolve_secret("file:" + str(d / ".." / "outside")) is None
    assert oidc_api.resolve_secret(str(d / "client")) is None  # a bare path is not accepted


def test_discovery_failure_is_cached_briefly():
    from context_compiler import oidc_api
    calls, now = [], [1000.0]

    def fetch(url, form=None):
        calls.append(url)
        raise OSError("down")
    cache = oidc_api.ProviderCache(fetch=fetch, clock=lambda: now[0])
    for _ in range(3):
        with pytest.raises(oidc_api.SignInFailed):
            cache.discovery("https://idp.example")
    assert len(calls) == 1
    now[0] += 11
    with pytest.raises(oidc_api.SignInFailed):
        cache.discovery("https://idp.example")
    assert len(calls) == 2


# ── fix round 2 ─────────────────────────────────────────────────────────────────────────────────────────────────

def _sso_user_with_token(s):
    _, code = _sign_in(s)
    pid = _exchange(s, code).json()["username"]
    from test_proxy_workspace_tokens import _write
    tok = _write(s.dsn, lambda c: (ws.set_member(c, "ws_default", pid, "user", "alice"),
                                   ws.create_token(c, "ws_default", pid, "t", 30, None, actor=pid))[1])["token"]
    return pid, tok


def test_dashboard_disable_of_an_sso_user_reaches_the_principal_and_the_proxy(s):
    import psycopg
    from context_compiler import identity
    from test_proxy_workspace_tokens import _identifier
    pid, tok = _sso_user_with_token(s)
    admin = make_user(s.app, "admin")
    headers = {"x-api-key": tok}
    with _identifier(s.dsn) as ident:
        assert isinstance(ident.resolve(headers, "127.0.0.1"), identity.Identity)
        r = s.c.patch(f"/api/auth/users/{pid}", json={"active": False}, headers=auth(admin.token))
        assert r.status_code == 200, r.text
        assert _db(s, "SELECT status FROM cc_principals WHERE principal_id = %s", (pid,))[0][0] == "disabled"
        epoch = _db(s, "SELECT epoch FROM cc_auth_meta")[0][0]
        got = identity.wait_for_ack(lambda: psycopg.connect(s.dsn, autocommit=True), epoch, timeout=5.0)
        assert got["pending"] == 0, got
        assert isinstance(ident.resolve(headers, "127.0.0.1"), identity.Refusal)
    r, code = _sign_in(s)
    assert code is None
    _assert_failure(s, r, "account_disabled")


def test_dashboard_delete_of_an_sso_user_keeps_it_out(s):
    _, code = _sign_in(s)
    pid = _exchange(s, code).json()["username"]
    admin = make_user(s.app, "admin")
    assert s.c.delete(f"/api/auth/users/{pid}", headers=auth(admin.token)).status_code == 200
    assert _db(s, "SELECT status FROM cc_principals WHERE principal_id = %s", (pid,))[0][0] == "disabled"
    r, code = _sign_in(s)
    assert code is None
    _assert_failure(s, r, "account_disabled")
    assert s.app.state.users.get_user(pid) is None


def _scim_principal_with_a_local_namesake(s, name="zoe"):
    import psycopg
    with psycopg.connect(s.dsn) as c:
        pid = ids.upsert_idp_user(c, "entra", "oid-" + name, name, name, None, True)
        c.commit()
    assert pid == name
    s.app.state.users.create_user(name, "a-long-local-password-2", "operator")  # not mirrored, not SSO-made
    return pid


def test_scim_never_touches_a_same_named_account_that_sso_did_not_create(s):
    pid = _scim_principal_with_a_local_namesake(s)
    _scim_patch_active(s, pid, False)
    assert s.app.state.users.get_user(pid).active is True  # not ours: left alone
    s.app.state.users.set_active(pid, False)
    _scim_patch_active(s, pid, True)
    assert s.app.state.users.get_user(pid).active is False  # never re-activated by SCIM


def test_sso_never_signs_into_a_same_named_account_it_did_not_create(s):
    pid = _scim_principal_with_a_local_namesake(s)
    s.mock.claims = {**s.mock.claims, "oid": "oid-" + pid, "preferred_username": pid}
    r, code = _sign_in(s)
    assert code is None
    _assert_failure(s, r, "username_conflict")


# ── fix round 3 ─────────────────────────────────────────────────────────────────────────────────────────────────

def _status(s, pid):
    return _db(s, "SELECT status FROM cc_principals WHERE principal_id = %s", (pid,))[0][0]


def test_dashboard_enable_undoes_a_dashboard_disable_of_an_sso_user(s):
    from context_compiler import identity
    from test_proxy_workspace_tokens import _identifier, _write
    _, code = _sign_in(s)
    pid = _exchange(s, code).json()["username"]
    admin = make_user(s.app, "admin")
    assert s.c.patch(f"/api/auth/users/{pid}", json={"active": False}, headers=auth(admin.token)).status_code == 200
    assert _status(s, pid) == "disabled"
    r = s.c.patch(f"/api/auth/users/{pid}", json={"active": True}, headers=auth(admin.token))
    assert r.status_code == 200 and r.json()["active"] is True, r.text
    assert _status(s, pid) == "active"
    _, code = _sign_in(s)
    assert code and _exchange(s, code).status_code == 200
    tok = _write(s.dsn, lambda c: (ws.set_member(c, "ws_default", pid, "user", "alice"),
                                   ws.create_token(c, "ws_default", pid, "t", 30, None, actor=pid))[1])["token"]
    with _identifier(s.dsn) as ident:
        assert isinstance(ident.resolve({"x-api-key": tok}, "127.0.0.1"), identity.Identity)


def test_enabling_an_unmarked_namesake_never_enables_the_idp_principal(s):
    pid = _scim_principal_with_a_local_namesake(s)
    _scim_patch_active(s, pid, False)
    admin = make_user(s.app, "admin")
    s.app.state.users.set_active(pid, False)
    r = s.c.patch(f"/api/auth/users/{pid}", json={"active": True}, headers=auth(admin.token))
    assert r.status_code == 200
    assert _status(s, pid) == "disabled"


def test_a_failed_principal_enable_rolls_the_store_back(s, monkeypatch):
    _, code = _sign_in(s)
    pid = _exchange(s, code).json()["username"]
    admin = make_user(s.app, "admin")
    assert s.c.patch(f"/api/auth/users/{pid}", json={"active": False}, headers=auth(admin.token)).status_code == 200

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(ids, "set_principal_active", boom)
    r = s.c.patch(f"/api/auth/users/{pid}", json={"active": True}, headers=auth(admin.token))
    assert r.status_code == 503
    assert s.app.state.users.get_user(pid).active is False  # never reported or left active
    assert _status(s, pid) == "disabled"


def test_a_refused_disable_restores_the_sso_principal(s, monkeypatch):
    _, code = _sign_in(s)
    pid = _exchange(s, code).json()["username"]
    admin = make_user(s.app, "admin")
    monkeypatch.setattr(s.app.state.users, "set_active", lambda *a, **k: False)  # the store refuses after withdraw
    r = s.c.patch(f"/api/auth/users/{pid}", json={"active": False}, headers=auth(admin.token))
    assert r.status_code == 400
    assert _status(s, pid) == "active"


def test_a_deleted_sso_account_is_unmarked_so_a_new_local_namesake_is_not_sso_made(s):
    _, code = _sign_in(s)
    pid = _exchange(s, code).json()["username"]
    admin = make_user(s.app, "admin")
    assert s.c.delete(f"/api/auth/users/{pid}", headers=auth(admin.token)).status_code == 200
    assert _db(s, "SELECT COUNT(*) FROM cc_sso_accounts WHERE username = %s", (pid,))[0][0] == 0
    r = s.c.post("/api/auth/users", json={"username": pid, "password": "a-long-local-password-3", "role": "viewer"},
                 headers=auth(admin.token))
    assert r.status_code == 409 and r.json()["error"] == "username_taken"  # the IdP principal keeps its name
    s.app.state.users.create_user(pid, "a-long-local-password-3", "viewer")  # a namesake made behind the route
    s.app.state.users.set_active(pid, False)
    _scim_patch_active(s, pid, True)
    assert s.app.state.users.get_user(pid).active is False  # SCIM never touched the local account
    r, code = _sign_in(s)
    assert code is None
    _assert_failure(s, r, "username_conflict")


# ── final fix wave ──────────────────────────────────────────────────────────────────────────────────────────────

PUBLIC = "https://cc.public.example"


def _public_app(s, monkeypatch, url=PUBLIC, *, https=False):
    """The same database behind a dashboard started with CC_DASHBOARD_PUBLIC_URL (read once, at startup). With
    `https` the test browser talks https (so it sends back Secure cookies, as a browser behind a TLS proxy would)."""
    from fastapi.testclient import TestClient
    monkeypatch.setenv("CC_DASHBOARD_PUBLIC_URL", url)
    app = server.create_app(s.dsn)
    c = (TestClient(app, raise_server_exceptions=False, base_url="https://dash.example:8741",
                    client=("203.0.113.7", 50000)) if https else remote_client(app))
    return SimpleNamespace(app=app, dsn=s.dsn, mock=s.mock, c=c)


def _cookie(resp, name):
    got = [h for h in resp.headers.get_list("set-cookie") if h.startswith(name + "=")]
    assert got, resp.headers.get_list("set-cookie")
    return got[0].lower()


def test_public_url_drives_the_redirect_uri_and_cookies_are_secure(s, monkeypatch):
    p = _public_app(s, monkeypatch)
    r = p.c.get("/auth/oidc/start", follow_redirects=False)
    assert r.status_code == 302, r.text
    q = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
    assert q["redirect_uri"] == PUBLIC + "/auth/oidc/callback"
    assert "secure" in _cookie(r, "cc_oidc").split("; ")  # an http request: Secure from the public URL
    p = _public_app(s, monkeypatch, https=True)
    cb, code = _sign_in(p)
    assert code, cb.text
    assert "secure" in _cookie(cb, BIND).split("; ")


def test_without_a_public_url_the_request_decides_as_before(s):
    r = s.c.get("/auth/oidc/start", follow_redirects=False)
    assert "secure" not in _cookie(r, "cc_oidc").split("; ")  # http request, no public URL


def test_exchange_origin_follows_the_public_url(s, monkeypatch):
    p = _public_app(s, monkeypatch, https=True)
    _, code = _sign_in(p)
    r = p.c.post("/api/auth/oidc/exchange", json={"code": code}, headers={"Origin": "http://dash.example:8741"})
    assert r.status_code == 403  # the request's own base URL is not the configured origin
    _, code = _sign_in(p)
    r = p.c.post("/api/auth/oidc/exchange", json={"code": code}, headers={"Origin": PUBLIC})
    assert r.status_code == 200, r.text
    assert "secure" in _cookie(r, COOKIE_NAME).split("; ")


def test_password_login_cookie_is_secure_with_an_https_public_url(s, monkeypatch):
    _db(s, "UPDATE cc_idp_settings SET sso_enabled = FALSE")
    p = _public_app(s, monkeypatch)
    u = make_user(p.app, "operator")
    r = p.c.post("/api/auth/login", json={"username": u.name, "password": u.password})
    assert r.status_code == 200
    assert "secure" in _cookie(r, COOKIE_NAME).split("; ")
    plain = _public_app(s, monkeypatch, "http://127.0.0.1:8741")  # http on loopback: allowed, not Secure
    u2 = make_user(plain.app, "operator")
    r = plain.c.post("/api/auth/login", json={"username": u2.name, "password": u2.password})
    assert r.status_code == 200 and "secure" not in _cookie(r, COOKIE_NAME).split("; ")


def test_a_new_dashboard_user_cannot_take_an_idp_principals_name(s):
    import psycopg
    with psycopg.connect(s.dsn) as c:
        pid = ids.upsert_idp_user(c, "entra", "oid-zara", "zara", "Zara", None, True)
        c.commit()
    admin = make_user(s.app, "admin")
    r = s.c.post("/api/auth/users", json={"username": pid, "password": "a-long-local-password-9", "role": "viewer"},
                 headers=auth(admin.token))
    assert r.status_code == 409 and r.json()["error"] == "username_taken", r.text
    assert s.app.state.users.get_user(pid) is None
    r = s.c.post("/api/auth/users", json={"username": "plain-local", "password": "a-long-local-password-9",
                                          "role": "viewer"}, headers=auth(admin.token))
    assert r.status_code == 200, r.text


def test_a_dashboard_delete_revokes_tokens_so_a_scim_re_enable_does_not_revive_them(s):
    from context_compiler import identity
    from test_proxy_workspace_tokens import _identifier
    pid, tok = _sso_user_with_token(s)
    admin = make_user(s.app, "admin")
    assert s.c.delete(f"/api/auth/users/{pid}", headers=auth(admin.token)).status_code == 200
    _scim_patch_active(s, pid, True)  # the next provisioning cycle re-enables the principal
    assert _status(s, pid) == "active"
    with _identifier(s.dsn) as ident:
        got = ident.resolve({"x-api-key": tok}, "127.0.0.1")
        assert isinstance(got, identity.Refusal) and got.reason == "token_revoked", got


def test_dashboard_role_follows_scim_and_mapping_changes_at_once(s):
    import psycopg
    _, code = _sign_in(s)
    body = _exchange(s, code).json()
    pid, mine = body["username"], auth(body["token"])
    admin = make_user(s.app, "admin")
    with psycopg.connect(s.dsn) as c:
        ws.mirror_users(c, [(admin.name, "admin", True)], complete=False)
        tok = ids.create_scim_token(c, "alice")
        c.commit()
    scim = {"Authorization": "Bearer " + tok, "Content-Type": "application/scim+json"}
    r = s.c.post("/scim/v2/Groups", headers=scim, content=json.dumps({
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"], "displayName": "Admins", "externalId": "g-adm",
        "members": [{"value": pid}]}))
    assert r.status_code == 201, r.text
    gid = r.json()["id"]
    assert s.c.get("/api/auth/users", headers=mine).status_code == 403  # a viewer
    r = s.c.put(f"/api/account/identity/role-mappings/{gid}", json={"role": "admin"}, headers=auth(admin.token))
    assert r.status_code == 200, r.text
    assert s.app.state.users.get_user(pid).role == "admin"  # from the identity admin route, no sign-in needed
    before = s.app.state.users.get_user(pid).token_version
    # a changed role ends the old tokens (update_role bumps token_version): the next sign-in carries the new one
    assert s.c.get("/api/auth/users", headers=mine).status_code == 401
    r = s.c.patch(f"/scim/v2/Groups/{gid}", headers=scim, content=json.dumps({
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
        "Operations": [{"op": "remove", "path": f'members[value eq "{pid}"]'}]}))
    assert r.status_code == 204, r.text
    assert s.app.state.users.get_user(pid).role == "viewer"
    assert s.app.state.users.get_user(pid).token_version > before  # the demotion ended the sessions again
    assert s.c.get("/api/auth/users", headers=mine).status_code == 401  # the same bearer, refused at once


def test_sso_sign_in_keeps_the_scim_user_name(s):
    import psycopg
    upn = "Kia.Wdzsyutfe+exm@sexdxoc.nrd"
    with psycopg.connect(s.dsn) as c:
        tok = ids.create_scim_token(c, "alice")
        c.commit()
    scim = {"Authorization": "Bearer " + tok, "Content-Type": "application/scim+json"}
    r = s.c.post("/scim/v2/Users", headers=scim, content=json.dumps({
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"], "userName": upn, "externalId": "oid-ada-0001"}))
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    s.mock.claims = {**s.mock.claims, "preferred_username": "something-else@contoso.com"}
    _, code = _sign_in(s)
    assert _exchange(s, code).json()["username"] == pid
    assert _db(s, "SELECT user_name FROM cc_idp_user_attrs WHERE principal_id = %s", (pid,)) == [(upn,)]
    r = s.c.get("/scim/v2/Users", headers=scim, params={"filter": f'userName eq "{upn}"'})
    assert [x["id"] for x in r.json()["Resources"]] == [pid]


def test_sso_sign_in_never_takes_an_unmirrored_local_name(s):
    s.app.state.users.create_user("ada", "a-long-local-password-1", "admin")  # not mirrored (as after a DB outage)
    _, code = _sign_in(s)
    body = _exchange(s, code).json()
    assert body["username"].startswith("ada.") and body["role"] == "viewer"
    assert s.app.state.users.get_user("ada").role == "admin"


def test_enabling_an_already_active_account_never_re_enables_the_idp_principal(s):
    _, code = _sign_in(s)
    pid = _exchange(s, code).json()["username"]
    _scim_patch_active(s, pid, False)
    s.app.state.users.set_active(pid, True)  # the store disagrees (say the belt-and-braces sync failed)
    admin = make_user(s.app, "admin")
    r = s.c.patch(f"/api/auth/users/{pid}", json={"active": True}, headers=auth(admin.token))
    assert r.status_code == 200, r.text
    assert _status(s, pid) == "disabled"  # the provider disabled it; a no-op enable does not undo that


def test_require_mfa_claim_policy_applies_to_oidc(s):
    """The org policy `require_mfa_claim`: an ID token without an MFA `amr` / `acr` is refused; with one it signs in."""
    import psycopg
    with psycopg.connect(s.dsn) as c:
        from context_compiler import saml_store
        saml_store.put_policy(c, True, "alice")
        c.commit()
    cb, code = _sign_in(s)
    assert code is None and cb.status_code == 400 and "<code>mfa_not_asserted</code>" in cb.text
    s.mock.claims = {**s.mock.claims, "amr": ["pwd", "mfa"]}
    cb, code = _sign_in(s)
    assert code, cb.text
    s.mock.claims = {k: v for k, v in s.mock.claims.items() if k != "amr"}
    s.mock.claims["acr"] = "mfa"
    cb, code = _sign_in(s)
    assert code, cb.text
