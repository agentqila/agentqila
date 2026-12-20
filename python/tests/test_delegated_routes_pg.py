"""Delegated access to the existing administrative routes (D-E1b) on scratch PostgreSQL: the org admin is unchanged; a
department admin, workspace admin, application owner or auditor reaches a route only when the Rust delegated decision
allows the route's action on the resource named in the path; every allow is audited; privacy gates still apply;
forged body/header scope is ignored."""
import psycopg
import pytest
from _scratch_pg import requires_postgres
from test_workspace_api_pg import w, _h  # noqa: F401
from _dash import auth, make_user
from context_compiler.dashboard.auth import Role

pytestmark = requires_postgres


@pytest.fixture
def d(w):
    """d1 holds w.ws (+ application app1); d2 holds ws2 (+ app2). out = department admin of d1; own = owner of app1;
    aud = org auditor; audd = auditor of d1; nobody = a viewer with no delegation."""
    from context_compiler import application_store as apps, delegation_store, workspace_store as wstore
    admin = _h(w, "admin")
    d1 = w.c.post("/api/account/departments", json={"name": "Governed"}, headers=admin).json()["id"]
    d2 = w.c.post("/api/account/departments", json={"name": "Other"}, headers=admin).json()["id"]
    extra = {n: make_user(w.app, Role.VIEWER) for n in ("own", "aud", "audd", "nobody")}
    with psycopg.connect(w.dsn) as conn:
        wstore.mirror_users(conn, [(u.name, Role.VIEWER, True) for u in extra.values()], complete=False)
        ws2 = wstore.create_workspace(conn, "Beta", "", [], None, [], [], False, "setup")
        conn.commit()
    for ws, dep in ((w.ws, d1), (ws2, d2)):
        version = w.c.get(f"/api/w/{ws}/department", headers=admin).json()["department_version"]
        r = w.c.put(f"/api/account/workspaces/{ws}/department", json={"department_id": dep, "expected_version": version},
                    headers=admin)
        assert r.status_code == 200, r.text
    with psycopg.connect(w.dsn) as conn:
        app1 = apps.create(conn, w.ws, {"name": "Svc", "client_profile": "codex"}, "setup")["application_id"]
        app2 = apps.create(conn, ws2, {"name": "Svc2", "client_profile": "codex"}, "setup")["application_id"]
        for who, role, kind, sid in ((w.users["out"].name, "department_admin", "department", d1),
                                     (extra["own"].name, "application_owner", "application", app1),
                                     (extra["aud"].name, "auditor", "org", "org_default"),
                                     (extra["audd"].name, "auditor", "department", d1)):
            delegation_store.create(conn, "org_default", {"principal_id": who, "role": role, "scope_kind": kind,
                                                          "scope_id": sid}, "setup", "org_admin")
        conn.commit()
    hs = {n: auth(u.token) for n, u in extra.items()}
    hs.update({n: _h(w, n) for n in ("admin", "out", "alice", "wsadm", "bob")})
    hs["dep"] = hs["out"]
    from types import SimpleNamespace
    return SimpleNamespace(w=w, d1=d1, d2=d2, ws2=ws2, app1=app1, app2=app2, h=hs, users={**w.users, **extra})


def _allows(w, actor=None):
    with psycopg.connect(w.dsn) as conn:
        q = "SELECT actor, resource_id, detail FROM cc_audit_log WHERE action='delegated_allow'"
        rows = conn.execute(q + (" AND actor=%s" if actor else "") + " ORDER BY id", (actor,) if actor else ()).fetchall()
    return rows


def _err(r):
    return (r.status_code, (r.json() or {}).get("error"))


def test_department_policy_routes(d):
    c, h = d.w.c, d.h
    p1, p2 = f"/api/account/departments/{d.d1}/policy", f"/api/account/departments/{d.d2}/policy"
    body = {"expected_version": 0, "policy": {"schema_version": 1, "permissions": {"enabled": False}}}
    # org admin unchanged, and writes no delegated_allow row
    assert c.get(p2, headers=h["admin"]).status_code == 200
    assert _allows(d.w) == []
    # department admin: own department read and write, another department cross_department
    assert c.get(p1, headers=h["dep"]).status_code == 200
    assert c.put(p1, json=body, headers=h["dep"]).status_code == 200
    assert _err(c.get(p2, headers=h["dep"])) == (403, "cross_department")
    assert _err(c.put(p2, json=body, headers=h["dep"])) == (403, "cross_department")
    # forged scope in headers/query/body is ignored: still the path's department
    forged = {**h["dep"], "X-CC-Scope": d.d2, "X-CC-Workspace": d.ws2}
    assert _err(c.put(p2 + f"?department_id={d.d1}", json={**body, "department_id": d.d1}, headers=forged))[0] in (400, 403)
    assert _err(c.put(p2, json=body, headers=forged)) == (403, "cross_department")
    # auditors write nothing; read of department policy is not an audit action
    assert _err(c.put(p1, json=body, headers=h["aud"])) == (403, "auditor_read_only")
    assert c.get(p1, headers=h["aud"]).status_code == 403
    # application owner and a user with no delegation get today's refusals
    assert c.get(p1, headers=h["own"]).status_code == 403
    assert _err(c.get(p1, headers=h["nobody"])) == (403, "account_only")
    assert c.put(p1, json=body, headers=h["nobody"]).json()["error"].startswith("forbidden: role")
    # preview: workspace in own department, target own department; target another department denied
    assert c.get(f"/api/account/workspaces/{d.w.ws}/department-preview/{d.d1}", headers=h["dep"]).status_code == 200
    assert _err(c.get(f"/api/account/workspaces/{d.w.ws}/department-preview/{d.d2}", headers=h["dep"])) == (403, "cross_department")
    rows = _allows(d.w, d.users["out"].name)
    assert len(rows) == 3 and all("delegated_role=department_admin" in r[2] for r in rows)
    assert {r[1] for r in rows} >= {d.d1}


def test_workspace_routes(d):
    c, h, ws, ws2 = d.w.c, d.h, d.w.ws, d.ws2
    # department admin (not a member) creates a workspace only inside its department
    made = c.post("/api/account/onboarding/workspace", headers=h["dep"],
                  json={"name": "New", "department_id": d.d1, "request_id": "req-e1b-0001"})
    assert made.status_code == 200, made.text
    assert _err(c.post("/api/account/onboarding/workspace", headers=h["dep"],
                       json={"name": "New2", "department_id": d.d2, "request_id": "req-e1b-0002"})) == (403, "cross_department")
    assert c.post("/api/account/onboarding/workspace", headers=h["nobody"],
                  json={"name": "N", "department_id": d.d1, "request_id": "req-e1b-0003"}).json()["error"].startswith("forbidden: role")
    # administers members and settings of its department's workspaces only
    assert c.get(f"/api/w/{ws}/members", headers=h["dep"]).status_code == 200
    who = d.users["nobody"].name
    assert c.put(f"/api/w/{ws}/members/{who}", json={"ws_role": "viewer"}, headers=h["dep"]).status_code == 200
    assert _err(c.put(f"/api/w/{ws2}/members/{who}", json={"ws_role": "viewer"}, headers=h["dep"])) == (403, "cross_department")
    assert c.patch(f"/api/account/workspaces/{ws}", json={"description": "x"}, headers=h["dep"]).status_code == 200
    # moving a workspace out of its department is org-admin only
    version = c.get(f"/api/w/{ws}/department", headers=h["admin"]).json()["department_version"]
    move = {"department_id": d.d2, "expected_version": version}
    assert _err(c.put(f"/api/account/workspaces/{ws}/department", json=move, headers=h["dep"])) == (403, "move_out_needs_org_admin")
    # workspace admin: administers its own workspace through the account route too; not another workspace
    assert c.patch(f"/api/account/workspaces/{ws}", json={"description": "y"}, headers=h["wsadm"]).status_code == 200
    assert c.patch(f"/api/account/workspaces/{ws2}", json={"description": "y"}, headers=h["wsadm"]).status_code == 403
    # status is a lifecycle change: department or org admin only
    assert _err(c.patch(f"/api/account/workspaces/{ws}", json={"status": "disabled"}, headers=h["wsadm"])) == (
        403, "status_change_needs_department_or_org_admin")
    assert _err(c.patch(f"/api/account/workspaces/{ws}", json={"name": "Alpha2", "status": "active"},
                        headers=h["wsadm"]))[0] == 403
    assert c.patch(f"/api/account/workspaces/{ws}", json={"status": "active"}, headers=h["dep"]).status_code == 200
    # auditors write nothing; a plain member keeps today's refusal
    assert _err(c.patch(f"/api/account/workspaces/{ws}", json={"description": "z"}, headers=h["aud"])) == (403, "auditor_read_only")
    assert _err(c.put(f"/api/w/{ws}/members/{who}", json={"ws_role": "viewer"}, headers=h["alice"])) == (403, "ws_admin_required")
    # org admin unchanged
    assert c.put(f"/api/account/workspaces/{ws}/department", json=move, headers=h["admin"]).status_code == 200


def test_privacy_gate_still_applies_to_delegated_callers(d):
    import json as _json
    from context_compiler import privacy_stage as ps, telemetry_rules as tr
    raw = {"version": 1, "catalog_version": str(tr.options()["catalog_version"]), "mode": "aggregate_only",
           "min_group_size": 5}
    with psycopg.connect(d.w.dsn) as conn:
        conn.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) VALUES (%s, jsonb_build_object("
                     "'telemetry_schema', %s::jsonb)) ON CONFLICT (workspace_id) DO UPDATE SET settings = EXCLUDED.settings",
                     (d.w.ws, _json.dumps(raw)))
        conn.commit()
    ps._reset_for_tests()
    try:
        assert _err(d.w.c.get(f"/api/w/{d.w.ws}/members", headers=d.h["dep"])) == (403, "aggregate_only")
    finally:
        ps._reset_for_tests()


def test_application_routes(d):
    c, h, ws = d.w.c, d.h, d.w.ws
    a1 = f"/api/w/{ws}/applications/{d.app1}"
    # the owner manages its own application only
    assert c.get(a1 + "/use-list", headers=h["own"]).status_code == 200
    assert c.post(a1 + "/credentials", headers=h["own"]).status_code == 200
    assert _err(c.get(f"/api/w/{d.ws2}/applications/{d.app2}/use-list", headers=h["own"])) == (403, "not_delegated")
    # an application named under another workspace is not found (lineage from the database, not the path pairing)
    assert c.get(f"/api/w/{ws}/applications/{d.app2}/use-list", headers=h["own"]).status_code == 404
    # department admin approves onboarding (runs access) in its department; not in another
    r = c.post(f"/api/account/workspaces/{ws}/applications/{d.app1}/runs-access", headers=h["dep"])
    assert r.status_code != 403, r.text
    assert _err(c.post(f"/api/account/workspaces/{d.ws2}/applications/{d.app2}/runs-access", headers=h["dep"])) == (403, "cross_department")
    assert c.post(f"/api/account/workspaces/{ws}/applications/{d.app1}/runs-access", headers=h["own"]).status_code == 403
    # auditor: read only
    assert _err(c.put(a1 + "/use-list", json={}, headers=h["aud"])) == (403, "auditor_read_only")
    rows = _allows(d.w, d.users["own"].name)
    assert len(rows) == 2 and all(r[1] == d.app1 and "delegated_role=application_owner" in r[2] for r in rows)


def test_audit_route_filtered_to_scope(d):
    c, h = d.w.c, d.h
    # make an audit row about each department's workspace
    for ws in (d.w.ws, d.ws2):
        assert c.patch(f"/api/account/workspaces/{ws}", json={"description": "a"}, headers=h["admin"]).status_code == 200
    every = c.get("/api/audit?limit=500", headers=h["admin"]).json()
    org = c.get("/api/audit?limit=500", headers=h["aud"])
    assert org.status_code == 200 and {r["resource_id"] for r in every} >= {r["resource_id"] for r in org.json()}
    assert {d.w.ws, d.ws2} <= {r["resource_id"] for r in org.json()}
    dep = c.get("/api/audit?limit=500", headers=h["audd"])
    assert dep.status_code == 200
    seen = {r["resource_id"] for r in dep.json()}
    assert d.w.ws in seen and d.ws2 not in seen and d.d2 not in seen
    # not an auditor: denied; a department admin holds no audit read
    assert c.get("/api/audit", headers=h["dep"]).status_code == 403
    assert c.get("/api/audit", headers=h["nobody"]).json()["error"].startswith("forbidden: role")
    # stored content is never reached through delegation
    assert c.get(f"/api/w/{d.w.ws}/tokens/all", headers=h["aud"]).status_code in (403, 404)
    assert any("action=delegated.audit.read" in r[2] for r in _allows(d.w, d.users["aud"].name))
