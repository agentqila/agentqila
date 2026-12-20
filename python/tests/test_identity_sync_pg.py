"""Automatic identity (directory sync) against a recorded Microsoft Graph stub and a scratch Postgres database: the Graph
client (paging, throttling, host allowlist, auth errors), preview and apply, idempotency, the safety cap, deactivation
with token revocation, what sync never touches (SCIM-made users, hand-made grants), sign-in provisioning, the schedule,
the routes and what never reaches a row or a response (the secret). No real network."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import identity_sync as sync  # noqa: E402
from context_compiler import identity_sync_runner as runner  # noqa: E402
from context_compiler import identity_sync_store as st  # noqa: E402
from context_compiler import idp_store as ids  # noqa: E402
from context_compiler import workspace_store as ws  # noqa: E402

SECRET = "s3cr3t-value-never-stored"
G1, G2, G3 = "grp-analysts", "grp-nested", "grp-ops"


def user(i, upn=None, active=True, mail=True):
    return {"@odata.type": "#microsoft.graph.user", "id": i, "userPrincipalName": upn or f"{i}@corp.test",
            "mail": f"{i}@corp.test" if mail else None, "displayName": i.upper(), "accountEnabled": active}


class Graph:
    """A recorded Graph: groups with their transitive members; pages of `page` items; a throttle script."""

    def __init__(self):
        self.groups = {G1: {"name": "Analysts", "members": [user("u1"), user("u2"), user("u3")]},
                       G2: {"name": "Nested", "members": [user("u3")]},
                       G3: {"name": "Ops", "members": [user("u4")]}}
        self.page = 2
        self.calls = []
        self.token_status = 200
        self.throttle = []  # statuses to answer before the real one
        self.forbid = False

    def __call__(self, method, url, headers=None, body=None, timeout=10):
        self.calls.append((method, url, dict(headers or {}), body))
        if self.throttle:
            return self.throttle.pop(0), b"{}", {"Retry-After": "0"}
        host = urlsplit(url).hostname
        if host == "login.microsoftonline.com":
            return self.token_status, json.dumps({"access_token": "tok-abc", "expires_in": 3600}).encode()
        assert host == "graph.microsoft.com", host
        if self.forbid:
            return 403, b"{}"
        path = url.split("/v1.0", 1)[1]
        m = re.match(r"/groups/([^/?]+)\?", path)
        if m:
            g = self.groups.get(m.group(1))
            return (200, json.dumps({"id": m.group(1), "displayName": g["name"]}).encode()) if g else (404, b"{}")
        m = re.match(r"/groups/([^/]+)/transitiveMembers\?(.*)", path)
        if m:
            items = self.groups[m.group(1)]["members"]
            skip = int(re.search(r"skiptoken=(\d+)", m.group(2)).group(1)) if "skiptoken" in m.group(2) else 0
            out = {"value": items[skip:skip + self.page]}
            if skip + self.page < len(items):
                out["@odata.nextLink"] = f"https://graph.microsoft.com/v1.0/groups/{m.group(1)}/transitiveMembers?$skiptoken={skip + self.page}"
            return 200, json.dumps(out).encode()
        if path.startswith("/groups?"):
            return 200, json.dumps({"value": [{"id": k, "displayName": v["name"]} for k, v in self.groups.items()]}).encode()
        if path.startswith("/users?") or path.startswith("/servicePrincipals?"):
            return 200, json.dumps({"value": []}).encode()
        raise AssertionError(path)


@pytest.fixture
def env(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    monkeypatch.setenv("CC_ENTRA_TEST_SECRET", SECRET)
    with scratch_dsn("cc_autoid") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            wid = ws.create_workspace(c, "Fin", "", [], None, [], [], False, "alice")
            dept = c.execute("SELECT department_id FROM cc_departments WHERE org_id = 'org_default' LIMIT 1").fetchone()[0]
            st.put_config(c, {"tenant_id": "contoso.onmicrosoft.com", "client_id": "11111111-2222-3333-4444-555555555555",
                              "client_secret_ref": "env:CC_ENTRA_TEST_SECRET"}, "alice")
            st.put_mapping(c, {"group_id": G1, "group_name": "Analysts", "level": "workspace", "target_id": wid, "role": "operator"}, "alice")
            st.put_mapping(c, {"group_id": G2, "level": "department", "target_id": dept, "role": "viewer"}, "alice")
            st.put_mapping(c, {"group_id": G3, "level": "org", "role": "operator"}, "alice")
            c.commit()
        yield SimpleNamespace(dsn=dsn, wid=wid, dept=dept, graph=Graph())


def q(dsn, sql, params=None):
    import psycopg
    with psycopg.connect(dsn) as c:
        cur = c.execute(sql, params)
        rows = cur.fetchall() if cur.description else None
        c.commit()
        return rows


def run(env, **kw):
    return sync.run(env.dsn, http=env.graph, sleep=lambda s: None, **kw)


def pid(env, ext):
    return q(env.dsn, "SELECT principal_id FROM cc_principals WHERE external_id = %s", (ext,))[0][0]


# -- the client --

def test_pages_follow_next_links_and_the_token_is_fetched_once(env):
    env.graph.page = 1
    out = run(env, apply=False)
    assert out["ok"] and out["plan"]["summary"]["create"] == 4
    tokens = [c for c in env.graph.calls if "login.microsoftonline.com" in c[1]]
    assert len(tokens) == 1
    assert SECRET.encode() in tokens[0][3]  # sent to Microsoft, nowhere else
    assert all(SECRET not in c[1] for c in env.graph.calls)


def test_throttling_is_retried_with_the_wait_asked_for(env):
    waits = []
    env.graph.throttle = [429, 503]
    out = sync.run(env.dsn, apply=False, http=env.graph, sleep=waits.append)
    assert out["ok"] and waits == [0.0, 0.0]


def test_persistent_throttling_fails_with_a_code(env):
    env.graph.throttle = [429] * 10
    out = run(env, apply=False)
    assert out["error"] == "throttled" and out["ok"] is False
    assert q(env.dsn, "SELECT outcome, error_code FROM cc_identity_sync_runs ORDER BY run_id DESC LIMIT 1") == [("error", "throttled")]


def test_a_next_link_off_the_providers_hosts_is_refused(env):
    c = sync.GraphClient(lambda *a, **k: (200, json.dumps({"value": [], "@odata.nextLink": "https://evil.example.com/steal"}).encode()),
                         "t", "c", "s")
    c._token = "x"
    with pytest.raises(sync.SyncFailure) as e:
        c.pages("https://graph.microsoft.com/v1.0/users")
    assert e.value.code == "host_not_allowed"


def test_auth_and_permission_errors_have_codes(env):
    env.graph.token_status = 401
    assert run(env, apply=False)["error"] == "auth_failed"
    env.graph.token_status = 200
    env.graph.forbid = True
    assert run(env, apply=False)["error"] == "insufficient_permissions"


def test_test_connection_reports_each_step(env):
    cfg = st.get_config(__import__("psycopg").connect(env.dsn))
    out = sync.test_connection(cfg, env.graph)
    assert out["ok"] and [s["step"] for s in out["steps"]] == ["configuration", "secret", "token", "read users", "read groups"]
    out = sync.test_connection({**cfg, "client_secret_ref": "env:CC_ENTRA_NOT_SET"}, env.graph)
    assert not out["ok"] and out["steps"][-1] == {"step": "secret", "ok": False, "error": "secret_unavailable"}
    assert not sync.test_connection({**cfg, "tenant_id": ""}, env.graph)["ok"]


def test_a_secret_value_is_not_a_reference(env):
    import psycopg
    with psycopg.connect(env.dsn) as c:
        for bad in (SECRET, "env:PATH", "env:CC_OIDC_SECRET", "file:/etc/passwd"):
            with pytest.raises(st.SyncError):
                st.put_config(c, {"client_secret_ref": bad}, "alice")
        for coming in ("okta", "google"):
            with pytest.raises(st.SyncError, match="coming"):
                st.put_config(c, {"provider": coming}, "alice")
        for bad in ({"interval_s": 5}, {"max_remove_pct": 101}, {"scope": "everyone"}, {"unknown": 1}, {}):
            with pytest.raises(st.SyncError):
                st.put_config(c, bad, "alice")


# -- preview and apply --

def test_preview_writes_nothing_but_the_run(env):
    out = run(env, apply=False)
    s = out["plan"]["summary"]
    assert (s["create"], s["group_create"], s["grant_add"]) == (4, 3, 5) and out["applied"] is False
    assert q(env.dsn, "SELECT COUNT(*) FROM cc_principals WHERE source <> 'local'") == [(0,)]
    assert q(env.dsn, "SELECT mode, outcome FROM cc_identity_sync_runs") == [("preview", "ok")]


def test_apply_creates_people_groups_and_grants_and_a_second_apply_is_empty(env):
    out = run(env, apply=True, actor="alice")
    assert out["ok"] and out["applied"] and not out["issues"]
    assert q(env.dsn, "SELECT COUNT(*) FROM cc_principals WHERE kind = 'user' AND created_by = 'idp'") == [(4,)]
    assert q(env.dsn, "SELECT COUNT(*) FROM cc_identity_sync_owned") == [(7,)]  # 4 people + 3 groups
    # workspace grants carry the owner mark; u3 is in G1 directly and through G2
    assert q(env.dsn, "SELECT principal_id, ws_role, added_by FROM cc_workspace_members WHERE workspace_id = %s AND added_by LIKE 'autosync:%%' ORDER BY principal_id", (env.wid,)) \
        == sorted([(pid(env, u), "operator", f"autosync:{G1}") for u in ("u1", "u2", "u3")])
    assert q(env.dsn, "SELECT role FROM cc_delegations WHERE principal_id = %s AND revoked_at IS NULL", (pid(env, "u3"),)) == [("auditor",)]
    assert q(env.dsn, "SELECT role FROM cc_identity_sync_grants WHERE principal_id = %s AND level = 'org'", (pid(env, "u4"),)) == [("operator",)]
    gid = q(env.dsn, "SELECT principal_id FROM cc_principals WHERE external_id = %s", (G1,))[0][0]
    assert {m for (m,) in q(env.dsn, "SELECT member_id FROM cc_group_members WHERE group_id = %s", (gid,))} == {pid(env, u) for u in ("u1", "u2", "u3")}
    assert q(env.dsn, "SELECT mode, outcome FROM cc_identity_sync_runs ORDER BY run_id DESC LIMIT 1") == [("apply", "ok")]
    assert q(env.dsn, "SELECT actor FROM cc_audit_log WHERE action = 'identity_sync_apply'") == [("alice",)]
    again = run(env, apply=True)
    s = again["plan"]["summary"]
    assert again["ok"] and sum(v for k, v in s.items() if k != "skipped") == 0, s


def test_the_secret_never_reaches_a_row(env):
    run(env, apply=True)
    tables = [r[0] for r in q(env.dsn, "SELECT tablename FROM pg_tables WHERE schemaname = current_schema() AND tablename LIKE 'cc_%'")]
    import psycopg
    with psycopg.connect(env.dsn) as c:
        for t in tables:
            dump = json.dumps([list(map(str, r)) for r in c.execute(f"SELECT * FROM {t}").fetchall()])
            assert SECRET not in dump, t


def test_a_leaver_is_deactivated_their_tokens_revoked_and_the_cap_asks_first(env):
    import psycopg
    run(env, apply=True)
    u2 = pid(env, "u2")
    with psycopg.connect(env.dsn) as c:
        tok = ws.create_token(c, env.wid, u2, "t", 30)["token_id"]
        c.commit()
    env.graph.groups[G1]["members"] = [m for m in env.graph.groups[G1]["members"] if m["id"] != "u2"]
    out = run(env, apply=True)
    # 1 of 4 managed users is 25 percent: over the 20 percent default
    assert out["ok"] is False and out["error"] == "cap_exceeded" and out["applied"] is False
    assert out["plan"]["cap"]["exceeded"] and q(env.dsn, "SELECT status FROM cc_principals WHERE principal_id = %s", (u2,)) == [("active",)]
    assert q(env.dsn, "SELECT outcome, error_code FROM cc_identity_sync_runs ORDER BY run_id DESC LIMIT 1") == [("refused", "cap_exceeded")]
    out = run(env, apply=True, confirm=True)
    assert out["ok"] and out["plan"]["summary"]["deactivate"] == 1
    assert q(env.dsn, "SELECT status FROM cc_principals WHERE principal_id = %s", (u2,)) == [("disabled",)]
    assert q(env.dsn, "SELECT revoked_at IS NOT NULL FROM cc_workspace_tokens WHERE token_id = %s", (tok,)) == [(True,)]
    assert q(env.dsn, "SELECT COUNT(*) FROM cc_workspace_members WHERE principal_id = %s", (u2,)) == [(0,)]
    assert q(env.dsn, "SELECT COUNT(*) FROM cc_identity_sync_grants WHERE principal_id = %s", (u2,)) == [(0,)]


def test_an_empty_directory_is_never_applied_even_confirmed(env):
    run(env, apply=True)
    for g in env.graph.groups.values():
        g["members"] = []
    out = run(env, apply=True, confirm=True)
    assert out["error"] == "empty_directory" and out["applied"] is False
    assert q(env.dsn, "SELECT COUNT(*) FROM cc_principals WHERE source <> 'local' AND status = 'active' AND kind = 'user'") == [(4,)]


def test_scim_made_users_and_hand_made_grants_are_not_touched(env):
    import psycopg
    with psycopg.connect(env.dsn) as c:
        scim = ids.upsert_idp_user(c, "entra", "u1", "u1@corp.test", "Scim U1", "x@y.test", True)
        c.execute("UPDATE cc_principals SET created_by = 'scim' WHERE principal_id = %s", (scim,))
        hand = ids.upsert_idp_user(c, "entra", "u2", "u2@corp.test", "Hand U2", None, True)
        c.execute("INSERT INTO cc_identity_sync_owned (principal_id, org_id) VALUES (%s, 'org_default')", (hand,))
        c.execute("INSERT INTO cc_workspace_members (workspace_id, principal_id, ws_role, added_by) VALUES (%s, %s, 'admin', 'alice')", (env.wid, hand))
        c.commit()
    out = run(env, apply=True)
    assert out["ok"] and {"id": "u1", "reason": "not_sync_managed"} in out["plan"]["skipped"]
    assert any(i["reason"] == "manual_grant_exists" for i in out["issues"])
    assert q(env.dsn, "SELECT ws_role, added_by FROM cc_workspace_members WHERE principal_id = %s", (hand,)) == [("admin", "alice")]
    assert q(env.dsn, "SELECT display_name FROM cc_principals WHERE principal_id = %s", (scim,)) == [("Scim U1",)]
    assert q(env.dsn, "SELECT COUNT(*) FROM cc_workspace_members WHERE principal_id = %s", (scim,)) == [(0,)]


def test_the_org_admin_role_is_never_given_unless_allowed(env):
    import psycopg
    with psycopg.connect(env.dsn) as c:
        st.put_mapping(c, {"group_id": G3, "level": "org", "role": "admin"}, "alice")
        st.put_config(c, {"ceiling": "admin"}, "alice")
        c.commit()
    out = run(env, apply=True)
    assert any(n["reason"] == "clamped_admin_to_operator" for n in out["plan"]["notes"])
    assert q(env.dsn, "SELECT role FROM cc_identity_sync_grants WHERE level = 'org'") == [("operator",)]
    with psycopg.connect(env.dsn) as c:
        st.put_config(c, {"allow_org_admin": True}, "alice")
        c.commit()
    run(env, apply=True)
    assert q(env.dsn, "SELECT role FROM cc_identity_sync_grants WHERE level = 'org'") == [("admin",)]


# -- sign-in --

def test_sign_in_provisioning_is_off_until_switched_on_and_never_claims_scim(env):
    import psycopg
    with psycopg.connect(env.dsn) as c:
        p = ids.upsert_idp_user(c, "entra", "u9", "u9@corp.test", "U9", None, True)
        assert sync.jit_at_sign_in(c, "entra", p, "u9", {"groups": [G1]}) is None  # off: nothing
        assert c.execute("SELECT COUNT(*) FROM cc_workspace_members WHERE principal_id = %s", (p,)).fetchone() == (0,)
        st.put_config(c, {"jit_enabled": True}, "alice")
        assert sync.jit_at_sign_in(c, "entra", p, "u9", {"groups": [G1, G3]}) == "operator"
        assert c.execute("SELECT ws_role FROM cc_workspace_members WHERE principal_id = %s", (p,)).fetchone() == ("operator",)
        assert sync.jit_at_sign_in(c, "entra", p, "u9", {"groups": []}) is None  # left every mapped group: grants go
        assert c.execute("SELECT COUNT(*) FROM cc_workspace_members WHERE principal_id = %s", (p,)).fetchone() == (0,)
        s = ids.upsert_idp_user(c, "entra", "u8", "u8@corp.test", "U8", None, True)
        c.execute("UPDATE cc_principals SET created_by = 'scim' WHERE principal_id = %s", (s,))
        assert sync.jit_at_sign_in(c, "entra", s, "u8", {"groups": [G1]}) is None
        assert c.execute("SELECT COUNT(*) FROM cc_workspace_members WHERE principal_id = %s", (s,)).fetchone() == (0,)
        c.rollback()


def test_groups_overage_looks_the_groups_up_and_a_failed_lookup_changes_nothing(env):
    import psycopg
    calls = []

    def http(method, url, headers=None, body=None, timeout=10):
        calls.append(url)
        if "login." in url:
            return 200, json.dumps({"access_token": "t"}).encode()
        return 200, json.dumps({"value": [{"@odata.type": "#microsoft.graph.group", "id": G1, "displayName": "A"}]}).encode()
    with psycopg.connect(env.dsn) as c:
        p = ids.upsert_idp_user(c, "entra", "u7", "u7@corp.test", "U7", None, True)
        st.put_config(c, {"jit_enabled": True}, "alice")
        claims = {"_claim_names": {"groups": "src1"}}
        assert sync.jit_at_sign_in(c, "entra", p, "u7", claims, http=http) is None  # a workspace grant, no org role
        assert c.execute("SELECT ws_role FROM cc_workspace_members WHERE principal_id = %s", (p,)).fetchone() == ("operator",)
        assert any("transitiveMemberOf" in u for u in calls)
        sync.jit_at_sign_in(c, "entra", p, "u7", claims, http=lambda *a, **k: (500, b"{}"))
        assert c.execute("SELECT ws_role FROM cc_workspace_members WHERE principal_id = %s", (p,)).fetchone() == ("operator",)
        c.rollback()


# -- the schedule --

def test_schedule_runs_only_when_switched_on_and_due(env):
    import psycopg
    assert runner.enabled({"CC_IDENTITY_SYNC": "on"}) and not runner.enabled({}) and not runner.enabled({"CC_IDENTITY_SYNC": "yes"})
    pool = SimpleNamespace(connection=lambda: psycopg.connect(env.dsn))
    got = []
    r = runner.SyncRunner(lambda: SimpleNamespace(_pool=pool), sync=lambda db, **kw: got.append(kw) or {"ok": True}, clock=lambda: 1_000_000.0)
    assert r.tick() is None and got == []  # schedule not switched on in the page
    with psycopg.connect(env.dsn) as c:
        st.put_config(c, {"schedule_enabled": True, "interval_s": 600}, "alice")
        c.commit()
    assert r.tick() == {"ok": True} and got[0]["trigger"] == "schedule" and got[0]["confirm"] is False
    with psycopg.connect(env.dsn) as c:
        st.record_run(c, "org_default", mode="apply", trigger="schedule", outcome="ok", error_code=None, counts={}, actor="s")
        c.commit()
    now = float(q(env.dsn, "SELECT EXTRACT(EPOCH FROM NOW())")[0][0])
    assert r.tick(now + 100) is None and len(got) == 1  # ran a moment ago
    assert r.tick(now + 700) == {"ok": True}  # interval passed


# -- the routes --

@pytest.fixture
def api(env, monkeypatch, tmp_path):
    import psycopg
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard import server
    monkeypatch.setenv("CC_DASHBOARD_USERS_PATH", str(tmp_path / "dashboard-users.json"))
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    monkeypatch.setattr(sync, "default_http", env.graph)
    app = server.create_app(env.dsn)
    admin, viewer = make_user(app, "admin"), make_user(app, "viewer")
    with psycopg.connect(env.dsn) as c:
        ws.mirror_users(c, [(admin.name, "admin", True), (viewer.name, "viewer", True)], complete=False)
        c.commit()
    return SimpleNamespace(env=env, c=remote_client(app), h=auth(admin.token), v=auth(viewer.token), app=app)


BASE = "/api/account/identity/auto"


def test_routes_are_admin_gated_and_in_both_tables():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES
    for m, p in [("GET", "/config"), ("PUT", "/config"), ("POST", "/test"), ("GET", "/groups"), ("POST", "/preview"),
                 ("POST", "/apply"), ("GET", "/runs"), ("GET", "/mappings"), ("POST", "/mappings"), ("DELETE", "/mappings/{mapping_id}")]:
        assert (m, BASE + p) in ROUTE_PERMISSIONS and (m, BASE + p) in ROUTE_SCOPES, (m, p)


def test_config_preview_apply_runs_over_http(api):
    c, h = api.c, api.h
    r = c.get(BASE + "/config", headers=h).json()
    assert r["config"]["configured"] and r["config"]["secret_resolves"] and SECRET not in json.dumps(r)
    assert [p["id"] for p in r["schema"]["providers"] if p["available"]] == ["entra"]
    assert c.put(BASE + "/config", json={"client_secret_ref": SECRET}, headers=h).status_code == 400
    assert c.put(BASE + "/config", json={"ceiling": "admin"}, headers=h).json()["config"]["ceiling"] == "admin"
    assert c.get(BASE + "/config", headers=api.v).status_code == 403
    assert c.post(BASE + "/test", headers=h).json()["ok"] is True
    assert [g["id"] for g in c.get(BASE + "/groups?q=ana", headers=h).json()["groups"]] == [G1]
    p = c.post(BASE + "/preview", headers=h).json()
    assert p["ok"] and p["applied"] is False and p["plan"]["summary"]["create"] == 4
    a = c.post(BASE + "/apply", json={}, headers=h).json()
    assert a["ok"] and a["applied"]
    assert c.post(BASE + "/apply", json={"confirm": "yes"}, headers=h).status_code == 400
    runs = c.get(BASE + "/runs", headers=h).json()["runs"]
    assert [r["mode"] for r in runs][:2] == ["apply", "preview"]
    audits = {r[0] for r in q(api.env.dsn, "SELECT action FROM cc_audit_log")}
    assert {"identity_sync_config", "identity_sync_test", "identity_sync_apply"} <= audits


def test_mappings_crud_and_a_department_admin_stays_in_their_department(api):
    import psycopg
    c, h = api.c, api.h
    got = c.post(BASE + "/mappings", json={"group_id": "grp-new", "level": "workspace", "target_id": api.env.wid, "role": "viewer"}, headers=h)
    assert got.status_code == 200
    mid = got.json()["mapping"]["mapping_id"]
    assert c.post(BASE + "/mappings", json={"group_id": "g", "level": "department", "target_id": api.env.dept, "role": "operator"}, headers=h).status_code == 400
    assert c.post(BASE + "/mappings", json={"group_id": "g", "level": "workspace", "target_id": "ws_nope", "role": "viewer"}, headers=h).status_code == 400
    # the viewer account becomes department admin of the default department
    with psycopg.connect(api.env.dsn) as conn:
        from context_compiler import delegation_store
        viewer = [u for u in ("viewer",)][0]
        name = q(api.env.dsn, "SELECT principal_id FROM cc_principals WHERE principal_id LIKE 'viewer%%' LIMIT 1")[0][0]
        delegation_store.create(conn, "org_default", {"principal_id": name, "role": "department_admin", "scope_kind": "department", "scope_id": api.env.dept}, "alice", "org_admin")
        conn.commit()
    v = api.v
    assert c.post(BASE + "/mappings", json={"group_id": "grp-dept", "level": "workspace", "target_id": api.env.wid, "role": "viewer"}, headers=v).status_code == 200
    assert c.post(BASE + "/mappings", json={"group_id": "grp-dept", "level": "org", "role": "viewer"}, headers=v).status_code == 403
    listed = c.get(BASE + "/mappings", headers=v).json()["mappings"]
    assert listed and all(m["level"] != "org" for m in listed)
    assert c.delete(BASE + f"/mappings/{mid}", headers=v).status_code == 200  # in their department
    assert c.delete(BASE + "/mappings/nope", headers=h).status_code == 404
    assert {"identity_sync_mapping"} <= {r[0] for r in q(api.env.dsn, "SELECT action FROM cc_audit_log")}
    assert c.put(BASE + "/config", json={"ceiling": "viewer"}, headers=v).status_code in (401, 403)


def test_outside_shared_mode_is_404(monkeypatch, tmp_path):
    from _dash import auth, local_client, make_user
    from context_compiler.dashboard import server
    monkeypatch.setenv("CC_DASHBOARD_USERS_PATH", str(tmp_path / "u.json"))
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    app = server.create_app(None)
    admin = make_user(app, "admin")
    assert local_client(app).get(BASE + "/config", headers=auth(admin.token)).status_code == 404


def test_cli_dry_run_apply_and_test(env, monkeypatch, capsys):
    from context_compiler import identity_sync_cli as cli
    monkeypatch.setattr(sync, "default_http", env.graph)

    def ns(**kw):
        return SimpleNamespace(**{"dsn": env.dsn, "json": False, "confirm": False, "dry_run": False, "apply": False, **kw})
    assert cli.run(ns(identity_command="sync", dry_run=True)) == 0
    out = capsys.readouterr().out
    assert "dry run (nothing written)" in out and "create 4" in out and "safety cap" in out
    assert q(env.dsn, "SELECT COUNT(*) FROM cc_principals WHERE source <> 'local'") == [(0,)]
    assert cli.run(ns(identity_command="sync", apply=True)) == 0
    assert "applied:" in capsys.readouterr().out
    assert q(env.dsn, "SELECT trigger_kind, actor FROM cc_identity_sync_runs ORDER BY run_id DESC LIMIT 1") == [("cli", "cli")]
    assert cli.run(ns(identity_command="test")) == 0 and "ok   token" in capsys.readouterr().out
    monkeypatch.delenv("CC_ENTRA_TEST_SECRET")
    assert cli.run(ns(identity_command="test")) == 1
    assert SECRET not in capsys.readouterr().out
