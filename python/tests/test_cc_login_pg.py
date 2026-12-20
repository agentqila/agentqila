"""`cc login` (C3 R3, Task 7): the OAuth device flow (RFC 8628) on a scratch Postgres database (never ccdb): `POST
/oauth/device`, the approve API (membership, active principal, rate limit), the device grant on `POST /oauth/token`
(pending / slow_down / denied / expired / once only) and the CLI writing Claude Code's settings against the test app.
Local mode answers 404."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import cli  # noqa: E402
from context_compiler import workspace_store as ws  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import PUBLIC, ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.scope import GLOBAL, ROUTE_SCOPES  # noqa: E402
from _dash import auth, local_client, make_user, remote_client  # noqa: E402

DEVICE = "/oauth/device"
TOKEN = "/oauth/token"
APPROVE = "/api/oauth/device/approve"
GRANT = "urn:ietf:params:oauth:grant-type:device_code"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}
DASH = "https://dash.example:8741"


def _db(dsn, sql, params=()):
    import psycopg
    with psycopg.connect(dsn) as c:
        cur = c.execute(sql, params)
        rows = cur.fetchall() if cur.description else None
        c.commit()
        return rows


@pytest.fixture
def s(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_login") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        member, outsider = make_user(app, "viewer"), make_user(app, "viewer")
        with psycopg.connect(dsn) as c:
            ws.mirror_users(c, [(member.name, "viewer", True), (outsider.name, "viewer", True)], complete=False)
            ws.set_member(c, "ws_default", member.name, "user", "alice")
            ws.put_settings(c, {"proxy_public_url": "https://proxy.example.com"}, "alice")
            c.commit()
        yield SimpleNamespace(app=app, dsn=dsn, member=member, outsider=outsider, c=remote_client(app))


def _start(c):
    r = c.post(DEVICE)
    assert r.status_code == 200, r.text
    return r.json()


def _poll(c, dev):
    return c.post(TOKEN, data={"grant_type": GRANT, "device_code": dev["device_code"]}, headers=FORM)


def _age(dsn):
    _db(dsn, "UPDATE cc_device_codes SET last_poll_at = NOW() - interval '10 seconds' WHERE last_poll_at IS NOT NULL")


def _approve(s, user, dev, workspace="ws_default", approve=True):
    return s.c.post(APPROVE, json={"user_code": dev["user_code"], "workspace_id": workspace, "approve": approve},
                    headers=auth(user.token))


def _status(s, dev):
    return _db(s.dsn, "SELECT status FROM cc_device_codes WHERE user_code = %s", (dev["user_code"],))


# -- routes -----------------------------------------------------------------------------------------------------

def test_routes_are_listed():
    assert ROUTE_PERMISSIONS[("POST", DEVICE)] == PUBLIC and ROUTE_SCOPES[("POST", DEVICE)] == GLOBAL
    assert ROUTE_PERMISSIONS[("POST", APPROVE)] == "token" and ROUTE_SCOPES[("POST", APPROVE)] == GLOBAL


def test_device_endpoints_answer_404_in_local_mode(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_login_local") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            c.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "local")
        app = server.create_app(dsn)
        c = local_client(app)
        assert c.post(DEVICE).status_code == 404
        u = make_user(app, "admin")
        r = c.post(APPROVE, json={"user_code": "BCDF-GHJK", "workspace_id": "ws_default", "approve": True},
                   headers=auth(u.token))
        assert r.status_code == 404
        assert c.post(TOKEN, data={"grant_type": GRANT, "device_code": "x"}, headers=FORM).status_code == 404


# -- lifecycle ---------------------------------------------------------------------------------------------------

def test_device_request_shape(s):
    d = _start(s.c)
    assert set(d) == {"device_code", "user_code", "verification_uri", "verification_uri_complete", "expires_in",
                      "interval"}
    assert d["expires_in"] == 600 and d["interval"] == 5
    assert d["verification_uri"].endswith("/device")
    assert d["verification_uri_complete"] == d["verification_uri"] + "?user_code=" + d["user_code"]


def test_pending_then_slow_down_then_approved_token_once(s):
    d = _start(s.c)
    r = _poll(s.c, d)
    assert r.status_code == 400 and r.json() == {"error": "authorization_pending"}
    assert _poll(s.c, d).json() == {"error": "slow_down"}
    ok = _approve(s, s.member, d)
    assert ok.status_code == 200 and ok.json() == {"ok": True}
    _age(s.dsn)
    r = _poll(s.c, d)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_type"] == "Bearer" and body["access_token"].startswith("ccwt_")
    assert body["proxy_url"] == "https://proxy.example.com" and body["workspace"] == "ws_default"
    assert r.headers["cache-control"] == "no-store"
    row = _db(s.dsn, "SELECT principal_id, workspace_id, kind FROM cc_workspace_tokens WHERE token_id = %s",
              (body["access_token"].split("_")[1],))
    assert row == [(s.member.name, "ws_default", "workspace_token")]
    _age(s.dsn)
    again = _poll(s.c, d)  # never a second token
    assert again.status_code == 400 and again.json()["error"] in ("invalid_grant", "expired_token")
    assert "access_token" not in again.text
    assert _db(s.dsn, "SELECT COUNT(*) FROM cc_workspace_tokens WHERE principal_id = %s", (s.member.name,)) == [(1,)]


def test_denied_expired_unknown(s):
    d = _start(s.c)
    assert _approve(s, s.member, d, approve=False).status_code == 200
    _age(s.dsn)
    assert _poll(s.c, d).json() == {"error": "access_denied"}
    d2 = _start(s.c)
    _db(s.dsn, "UPDATE cc_device_codes SET expires_at = NOW() - interval '1 second' WHERE user_code = %s",
        (d2["user_code"],))
    assert _poll(s.c, d2).json() == {"error": "expired_token"}
    r = s.c.post(TOKEN, data={"grant_type": GRANT, "device_code": "nonsense"}, headers=FORM)
    assert r.status_code == 400 and r.json() == {"error": "invalid_grant"}
    r = s.c.post(TOKEN, data={"grant_type": GRANT}, headers=FORM)
    assert r.status_code == 400 and r.json()["error"] in ("invalid_grant", "invalid_request")


# -- approve API -------------------------------------------------------------------------------------------------

def test_approve_requires_a_member_and_leaves_the_code_pending_otherwise(s):
    d = _start(s.c)
    assert _approve(s, s.outsider, d).status_code == 403
    assert _status(s, d) == [("pending",)]
    assert _approve(s, s.member, d, workspace="ws_nope").status_code == 403
    assert _status(s, d) == [("pending",)]
    assert s.c.post(APPROVE, json={"user_code": d["user_code"], "workspace_id": "ws_default", "approve": True}
                    ).status_code == 401


def test_approve_refuses_a_disabled_principal(s):
    import psycopg
    d = _start(s.c)
    with psycopg.connect(s.dsn) as c:
        c.execute("UPDATE cc_principals SET status = 'disabled' WHERE principal_id = %s", (s.member.name,))
        c.commit()
    assert _approve(s, s.member, d).status_code == 403
    assert _status(s, d) == [("pending",)]


def test_approve_validates_input_and_unknown_code(s):
    h = auth(s.member.token)
    for body in ({}, {"user_code": 5, "workspace_id": "ws_default", "approve": True},
                 {"user_code": "BCDF-GHJK", "workspace_id": "ws_default"},
                 {"user_code": "BCDF-GHJK", "workspace_id": "ws_default", "approve": "yes"}):
        assert s.c.post(APPROVE, json=body, headers=h).status_code == 400, body
    r = s.c.post(APPROVE, json={"user_code": "BCDF-GHJK", "workspace_id": "ws_default", "approve": True}, headers=h)
    assert r.status_code == 404
    d = _start(s.c)
    assert _approve(s, s.member, d).status_code == 200
    assert _approve(s, s.member, d).status_code == 404  # no longer pending


def test_user_code_attempts_are_rate_limited_per_user(s):
    h = auth(s.member.token)
    body = {"user_code": "BCDF-GHJK", "workspace_id": "ws_default", "approve": True}
    seen = [s.c.post(APPROVE, json=body, headers=h).status_code for _ in range(30)]
    assert 429 in seen and seen[0] == 404
    d = _start(s.c)  # blocked even with a right code
    assert _approve(s, s.member, d).status_code == 429
    assert _status(s, d) == [("pending",)]
    assert _approve(s, s.outsider, d).status_code == 403  # another user is not affected


def test_membership_lost_before_the_poll_issues_no_token(s):
    import psycopg
    d = _start(s.c)
    assert _approve(s, s.member, d).status_code == 200
    with psycopg.connect(s.dsn) as c:
        ws.remove_member(c, "ws_default", s.member.name, "alice")
        c.commit()
    _age(s.dsn)
    r = _poll(s.c, d)
    assert r.status_code == 400 and "access_token" not in r.text
    assert _db(s.dsn, "SELECT COUNT(*) FROM cc_workspace_tokens WHERE principal_id = %s", (s.member.name,)) == [(0,)]


# -- CLI ---------------------------------------------------------------------------------------------------------

class _AppHttp:
    """The CLI's injectable HTTP client over the FastAPI TestClient: `post_form(url, data) -> (status, json)`."""

    def __init__(self, client):
        self.client = client

    def post_form(self, url, data):
        path = "/" + url.split("/", 3)[3]
        r = self.client.post(path, data=data, headers=FORM)
        return r.status_code, r.json()


def _answering(s, approve=True):
    """A sleep that stands for the person: approves (or denies) the newest code, then lets the next poll through."""
    def sleep(_):
        code = _db(s.dsn, "SELECT user_code FROM cc_device_codes ORDER BY expires_at DESC LIMIT 1")[0][0]
        assert s.c.post(APPROVE, json={"user_code": code, "workspace_id": "ws_default", "approve": approve},
                        headers=auth(s.member.token)).status_code == 200
        _age(s.dsn)
    return sleep


def test_cli_login_writes_merged_settings_and_keeps_other_keys(s, tmp_path, capsys):
    target = tmp_path / ".claude" / "settings.json"
    target.parent.mkdir()
    target.write_text(json.dumps({"model": "opus", "env": {"KEEP": "1"}, "permissions": {"allow": ["Bash(ls)"]}}))
    rc = cli.login(DASH, str(target), False, http=_AppHttp(s.c), sleep=_answering(s))
    assert rc == 0
    got = json.loads(target.read_text())
    assert got["model"] == "opus" and got["permissions"] == {"allow": ["Bash(ls)"]} and got["env"]["KEEP"] == "1"
    assert got["env"]["ANTHROPIC_BASE_URL"] == "https://proxy.example.com"
    hdr = got["env"]["ANTHROPIC_CUSTOM_HEADERS"]
    assert hdr.startswith("X-CC-Token: ccwt_")
    token = hdr.split(": ", 1)[1]
    out = capsys.readouterr().out
    assert token not in out and token[:21] in out and token[22:30] not in out  # only the ccwt_<id> prefix is shown
    assert "ANTHROPIC_BASE_URL" in out and "ANTHROPIC_CUSTOM_HEADERS" in out
    assert [p.name for p in target.parent.iterdir()] == ["settings.json"]  # no temp file left


def test_cli_login_creates_the_file_and_no_write_leaves_it_alone(s, tmp_path, capsys):
    new = tmp_path / "deep" / "settings.json"
    assert cli.login(DASH, str(new), False, http=_AppHttp(s.c), sleep=_answering(s)) == 0
    assert json.loads(new.read_text())["env"]["ANTHROPIC_BASE_URL"] == "https://proxy.example.com"
    skipped = tmp_path / "none.json"
    assert cli.login(DASH, str(skipped), True, http=_AppHttp(s.c), sleep=_answering(s)) == 0
    assert not skipped.exists()
    assert "ccwt_" in capsys.readouterr().out


def test_cli_login_denied_expired_and_unreadable_settings(s, tmp_path):
    target = tmp_path / "settings.json"
    assert cli.login(DASH, str(target), False, http=_AppHttp(s.c), sleep=_answering(s, approve=False)) == 1
    assert not target.exists()
    assert cli.login(DASH, str(target), False, http=_AppHttp(s.c), sleep=lambda _: _age(s.dsn),
                     max_wait=11) == 1  # nobody answered
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert cli.login(DASH, str(bad), False, http=_AppHttp(s.c), sleep=_answering(s)) == 1
    assert bad.read_text() == "{not json"  # never overwritten


def test_cli_main_dispatch_and_telemetry_still_works(capsys):
    assert cli.main(["telemetry", "datasheet", "--format", "json"]) == 0
    json.loads(capsys.readouterr().out)
    with pytest.raises(SystemExit):
        cli.main(["login"])  # --dashboard is required


def test_verification_uri_uses_the_public_url(s, monkeypatch):
    monkeypatch.setenv("CC_DASHBOARD_PUBLIC_URL", "https://cc.public.example")
    app = server.create_app(s.dsn)
    d = _start(remote_client(app))
    assert d["verification_uri"] == "https://cc.public.example/device"
    assert d["verification_uri_complete"] == "https://cc.public.example/device?user_code=" + d["user_code"]
