"""The consolidated Users view (admin_users): GET /api/admin/users, .../access, .../history in local mode, and
POST /api/auth/users with a generated one-time password. Fake connections and the real Rust core; no database."""
from __future__ import annotations

import contextlib
import datetime as dt
import secrets

import pytest

fastapi = pytest.importorskip("fastapi")

from context_compiler import admin_users, catalog, catalog_store  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

NODES = [{"id": "org_default", "parent": None, "name": "Organization"}, {"id": "cat_a", "parent": "org_default", "name": "Alpha"},
         {"id": "ns_sales", "parent": "cat_a", "name": "Sales"}, {"id": "ns_ops", "parent": "cat_a", "name": "Ops"}]
GRANTS = {"viewer-g": [{"scope": "ns_ops", "privilege": "content"}]}
SSO: set = set()
WHEN = dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc)
PRINCIPALS = [("svc-ci", "service_principal", "CI bot", "local", "active", WHEN), ("bot-7", "agent", "Agent 7", "local", "disabled", WHEN),
              ("sam-idp", "user", "Sam Idp", "scim", "active", WHEN)]
TOKENS = [("svc-ci", 2)]
LOGINS = [("ghost", WHEN)]
HISTORY: list = []
SEEN: list = []


class _Cur:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class _Conn:
    @contextlib.contextmanager
    def transaction(self):
        yield

    def execute(self, sql, params=()):
        q = " ".join(sql.split())
        SEEN.append(q)
        if q.startswith("SELECT principal_id, kind, display_name, source"):
            return _Cur(PRINCIPALS)
        if q.startswith("SELECT username FROM cc_sso_accounts"):
            return _Cur([(u,) for u in params[0] if u in SSO])
        if "FROM cc_group_members gm" in q:
            return _Cur([])
        if q.startswith("SELECT principal, scope_id, privilege FROM cc_catalog_grants"):
            return _Cur([(p, g["scope"], g["privilege"]) for p in params[0] for g in GRANTS.get(p, [])])
        if q.startswith("SELECT principal_id, COUNT(*) FROM cc_workspace_tokens"):
            return _Cur(TOKENS)
        if q.startswith(("SELECT created_by, COUNT(*)", "SELECT principal_id, COUNT(*) FROM cc_service_credentials")):
            return _Cur([])
        if q.startswith("SELECT 1 FROM cc_principals WHERE principal_id"):
            return _Cur([])
        if q.startswith("INSERT INTO cc_workspace_members"):  # a new local account joins ws_default (workspaces on)
            return _Cur([])
        if q.startswith("SELECT actor, MAX(timestamp)"):
            return _Cur(LOGINS)
        if q.startswith("SELECT id, timestamp, action, resource_id, actor, detail FROM cc_audit_log"):
            return _Cur(HISTORY)
        if "FROM cc_service_credentials c" in q or "FROM cc_workspace_tokens WHERE principal_id = ANY" in q:
            return _Cur([])
        raise AssertionError("unexpected statement: " + q[:120])

    def rollback(self):
        pass

    def commit(self):
        pass


class _Pool:
    @contextlib.contextmanager
    def connection(self):
        yield _Conn()


class FakeDB:
    read_only = False
    _pool = _Pool()
    audit: list = []
    fail_audit = False

    def reap_stale_spans(self, *a, **k):
        return 0

    def alert_job_connection(self):
        return _Conn()

    def mirror_users(self, *a, **k):
        return None

    def log_audit(self, **kw):
        if FakeDB.fail_audit:
            raise RuntimeError("down")
        FakeDB.audit.append(kw)

    def guard_settings(self):
        from context_compiler.guard_store import settings_rows
        return settings_rows([])


class _Cache:
    mode = "local"

    def get(self, conn):
        return catalog.snapshot("local", NODES, 1)


@pytest.fixture
def app(monkeypatch):
    FakeDB.audit, FakeDB.fail_audit = [], False
    HISTORY.clear()
    SEEN.clear()
    SSO.clear()
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    from context_compiler import workspace_store
    monkeypatch.setattr(workspace_store, "current_epoch", lambda conn: 1)  # the principal mirror is not under test
    monkeypatch.setattr(workspace_store, "mirror_users", lambda conn, rows, complete=False: None)
    monkeypatch.setattr(catalog_store, "read_nodes", lambda conn: (1, NODES))
    monkeypatch.setattr(catalog_store, "grants_for", lambda conn, sub: GRANTS.get(sub, []))
    a = server.create_app("")
    a.state.catalog_cache = _Cache()
    return a


def _get(app, who, path):
    return remote_client(app).get(path, headers=auth(who.token))


def test_list_has_every_account_and_the_service_principals_with_a_summary(app):
    admin, op, viewer = make_user(app, "admin"), make_user(app, "operator"), make_user(app, "viewer")
    app.state.users.set_active(viewer.name, False)
    r = _get(app, admin, "/api/admin/users")
    assert r.status_code == 200, r.text
    body = r.json()
    rows = {u["id"]: u for u in body["users"]}
    assert rows[admin.name]["kind"] == "person" and rows[admin.name]["role"] == "admin" and rows[admin.name]["source"] == "local"
    assert rows[admin.name]["reaches"] == 2 and rows[op.name]["reaches"] == 2  # both schemas, by org role
    assert rows[viewer.name]["active"] is False and rows[viewer.name]["reaches"] == 0
    assert rows["svc-ci"]["kind"] == "service" and rows["svc-ci"]["credentials"] == 2 and rows["bot-7"]["kind"] == "agent"
    assert rows["bot-7"]["active"] is False and rows["svc-ci"]["mfa"] is None
    s = body["summary"]
    people = [u for u in body["users"] if u["kind"] == "person"]  # the throwaway store may hold other accounts too
    assert s["people"] == len(people) and s["service"] == 2 and s["total"] == len(body["users"])
    sam = rows["sam-idp"]  # a person the identity provider made: no local account, no MFA fact, source from the principal
    assert (sam["kind"], sam["source"], sam["local"], sam["mfa"]) == ("person", "scim", False, None)
    assert s["disabled"] == sum(not u["active"] for u in people) >= 1 and s["active"] == s["people"] - s["disabled"]
    assert s["admins"] == sum(u["role"] == "admin" and u["active"] for u in people) >= 1
    assert s["without_mfa"] >= 2 and s["never_signed_in"] >= 3 and s["idp_managed"] == 1 and s["local_managed"] == s["people"] - 1
    assert set(body["instance"]) == {"api_key", "push_token"} and body["truncated"] is False
    for u in body["users"]:
        assert not ({"password_hash", "token", "secret", "mfa_record"} & set(u))


def test_a_recorded_sign_in_fills_in_when_the_store_forgot_it(app):
    admin = make_user(app, "admin")
    admin_row = lambda: {u["id"]: u for u in _get(app, admin, "/api/admin/users").json()["users"]}  # noqa: E731
    assert admin_row()[admin.name]["last_sign_in"] is None
    LOGINS[:] = [(admin.name, WHEN)]
    assert admin_row()[admin.name]["last_sign_in"] == WHEN.isoformat()


def test_only_admins_may_ask(app):
    op, viewer = make_user(app, "operator"), make_user(app, "viewer")
    for who in (op, viewer):
        for path in ("/api/admin/users", f"/api/admin/users/{who.name}/access", f"/api/admin/users/{who.name}/history"):
            assert _get(app, who, path).status_code == 403
    assert remote_client(app).get("/api/admin/users").status_code == 401


def test_access_is_rusts_level_and_source_for_every_node(app, monkeypatch):
    admin = make_user(app, "admin")
    app.state.users.create_user("viewer-g", "a-long-local-password-1", "viewer")
    r = _get(app, admin, "/api/admin/users/viewer-g/access")
    assert r.status_code == 200, r.text
    body = r.json()
    by = {n["id"]: n for n in body["nodes"]}
    assert [n["id"] for n in body["nodes"]] == [n["id"] for n in NODES] and by["ns_sales"]["kind"] == "namespace"
    # local mode: the organization role decides the level (a viewer's grant is capped by its role)
    assert (by["ns_sales"]["level"], by["ns_sales"]["source"]) == ("read", "Org role viewer")
    assert body["org_role"] == {"role": "viewer", "source": "local account", "managed": False}
    assert body["reaches"] == 2 and body["status"] == "active" and body["credentials"] == []
    assert _get(app, admin, "/api/admin/users/nobody/access").status_code == 404
    assert _get(app, admin, "/api/admin/users/bad%20name/access").status_code == 404


def test_access_of_a_disabled_account_reaches_nothing_and_says_why(app):
    admin, gone = make_user(app, "admin"), make_user(app, "operator")
    app.state.users.set_active(gone.name, False)
    body = _get(app, admin, f"/api/admin/users/{gone.name}/access").json()
    assert body["reaches"] == 0 and body["status"] == "disabled"
    assert {n["level"] for n in body["nodes"]} == {"none"} and {n["source"] for n in body["nodes"]} == {"Account disabled"}


def test_level_rows_name_where_a_grant_comes_from(monkeypatch):
    # the label is what is tested: Rust's answer is stubbed to a grant on the catalog (local mode never answers one)
    monkeypatch.setattr(catalog, "effective", lambda snap, who, scope: (
        {"privilege": "read", "source": {"kind": "grant", "on": "cat_a"}, "capped": False} if scope in ("cat_a", "ns_sales") else None))
    rows = admin_users.level_rows(None, NODES, {}, active=True, role="")
    by = {r["id"]: r for r in rows}
    assert (by["cat_a"]["source"], by["ns_sales"]["source"]) == ("Granted here", "Inherited from Alpha")
    assert by["org_default"]["level"] == "none"


def test_history_is_about_the_account_or_by_it_and_keeps_only_safe_fields(app):
    admin = make_user(app, "admin")
    app.state.users.create_user("ann", "a-long-local-password-1", "viewer")
    HISTORY[:] = [(3, WHEN, "user_password_reset", "ann", "root", ""),
                  (2, WHEN, "user_update", "ann", "root", "role=operator password=hunter2 acked=1 pending=0"),
                  (1, WHEN, "user_update", "bob", "ann", "active=false")]
    r = _get(app, admin, "/api/admin/users/ann/history")
    assert r.status_code == 200, r.text
    rows = r.json()["rows"]
    assert [(x["action"], x["direction"], x["stage"]) for x in rows] == [
        ("user_password_reset", "about", "requested"), ("user_update", "about", "done"), ("user_update", "by", "done")]
    assert rows[1]["detail"] == {"role": "operator"}
    assert "hunter2" not in r.text
    assert r.json()["truncated"] is False and r.json()["window_days"] == admin_users.HISTORY_DAYS
    assert _get(app, admin, "/api/admin/users/nobody/history").status_code == 404


def test_shared_mode_has_no_local_access_or_history(app):
    admin = make_user(app, "admin")
    app.state.install_mode = "shared"
    assert _get(app, admin, f"/api/admin/users/{admin.name}/access").status_code == 404
    assert _get(app, admin, f"/api/admin/users/{admin.name}/history").status_code == 404


def test_create_with_a_generated_password_shows_it_once_and_stores_a_hash(app):
    admin = make_user(app, "admin")
    c = remote_client(app)
    name = "newbie-" + secrets.token_hex(3)
    r = c.post("/api/auth/users", headers=auth(admin.token), json={"username": name, "role": "operator", "generate_password": True})
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    pw = r.json()["password"]
    assert r.json()["username"] == name and r.json()["role"] == "operator" and len(pw) >= 16
    u = app.state.users.get_user(name)
    assert u is not None and u.check_password(pw) and pw not in u.password_hash
    assert [(a["action"], a["resource_id"]) for a in FakeDB.audit if a["action"] == "user_create"] == [("user_create", name)]
    assert pw not in repr(FakeDB.audit)
    again = c.post("/api/auth/users", headers=auth(admin.token), json={"username": name, "generate_password": True})
    assert again.status_code == 400 and "password" not in again.json()


def test_create_with_a_generated_password_needs_the_audit_row_first(app):
    admin = make_user(app, "admin")
    FakeDB.fail_audit = True
    name = "newbie-" + secrets.token_hex(3)
    r = remote_client(app).post("/api/auth/users", headers=auth(admin.token), json={"username": name, "generate_password": True})
    assert r.status_code == 503 and app.state.users.get_user(name) is None


def test_create_refuses_a_password_and_a_generated_one_together_and_bad_names(app):
    admin = make_user(app, "admin")
    c = remote_client(app)
    both = c.post("/api/auth/users", headers=auth(admin.token),
                  json={"username": "x1", "password": "a-long-local-password-1", "generate_password": True})
    assert both.status_code == 400 and app.state.users.get_user("x1") is None
    assert c.post("/api/auth/users", headers=auth(admin.token), json={"username": "grp_x", "generate_password": True}).status_code == 400
    op = make_user(app, "operator")
    assert c.post("/api/auth/users", headers=auth(op.token), json={"username": "y1", "generate_password": True}).status_code == 403
