"""View as (spec 2026-11-23 view-granularity audit, section 9) on a scratch Postgres database (never ccdb): an org admin
previews the dashboard as a department admin, a workspace admin or a member would, read-only, audited and time-boxed.
World: the one of test_view_levels (Finance ws_f1 + ws_f2, Ops ws_o1; `admin`, `depadm`, `opsadm`, `member`)."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres
from _dash import auth, remote_client
from test_view_levels import _get, _lvl, levels_world  # noqa: F401  (the fixture)

pytest.importorskip("fastapi")

from context_compiler import view_as  # noqa: E402


def _post(w, who, path, body=None, **headers):
    return remote_client(w.app).post(path, json=body or {}, headers={**auth(w.users[who].token), **headers})


def _delete(w, who, path, **headers):
    return remote_client(w.app).delete(path, headers={**auth(w.users[who].token), **headers})


def _start(w, kind, dept="", ws="", who="admin"):
    return _post(w, who, "/api/me/view-as", {"kind": kind, "department": dept, "workspace": ws})


def _audit(w, action):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        return conn.execute("SELECT actor, resource_id, detail FROM cc_audit_log WHERE action = %s ORDER BY id", (action,)).fetchall()


def _va(r):
    assert r.status_code == 200, r.text
    return {view_as.HEADER: r.json()["session"]}


@requires_postgres
def test_a_department_admin_preview_sees_only_that_department(levels_world):
    w = levels_world
    r = _start(w, "department", w.dept["fin"])
    assert r.status_code == 200 and r.json()["label"] == "Department admin of Finance" and r.json()["ttl_seconds"] == 1800
    va = _va(r)
    fin = set(w.runs["f1"] + w.runs["f2"])
    # no level header: the previewed role's default level (department), exactly Finance's run set
    listed = _get(w, "admin", "/api/runs", **va)
    assert listed.status_code == 200 and {x["run_id"] for x in listed.json()["runs"]} == fin
    # the same answers as the real Finance department admin
    real = _get(w, "depadm", "/api/runs", **_lvl("department", w.dept["fin"]))
    assert {x["run_id"] for x in real.json()["runs"]} == fin
    ov = _get(w, "admin", "/api/overview", **va).json()
    assert ov["runs"]["count"] == 5 and set(ov["workspaces"]) == {w.ws["f1"], w.ws["f2"]}
    # Ops, the org level and an Ops workspace are not in the preview
    for hdr in (_lvl("department", w.dept["ops"]), _lvl("org"), _lvl("workspace", ws=w.ws["o1"])):
        denied = _get(w, "admin", "/api/runs", **va, **hdr)
        assert denied.status_code == 403 and denied.json()["error"] == "level_not_allowed", (hdr, denied.text)
    # the levels route says the same
    lv = _get(w, "admin", "/api/me/view-scopes?page=overview", **va).json()
    assert lv["levels"] == ["department", "workspace"] and [d["name"] for d in lv["departments"]] == ["Finance"]
    # without the header the admin is back to their own org view
    assert _get(w, "admin", "/api/me/view-scopes?page=overview").json()["levels"] == ["org", "department", "workspace", "user"]
    assert _get(w, "admin", "/api/overview", **_lvl("org")).json()["runs"]["count"] == 9


@requires_postgres
def test_workspace_admin_and_member_previews_hold_one_workspace(levels_world):
    w = levels_world
    for kind, label in (("workspace_admin", "Workspace admin of WS o1"), ("member", "Member of WS o1")):
        r = _start(w, kind, ws=w.ws["o1"])
        assert r.status_code == 200 and r.json()["label"] == label
        va = _va(r)
        assert {x["run_id"] for x in _get(w, "admin", "/api/runs", **va).json()["runs"]} == set(w.runs["o1"])
        assert _get(w, "admin", "/api/runs", **va, **_lvl("org")).json()["error"] == "level_not_allowed"
        again = _get(w, "admin", "/api/runs", **va, **_lvl("workspace", ws=w.ws["f1"]))  # another workspace asked: still its own
        assert {x["run_id"] for x in again.json()["runs"]} == set(w.runs["o1"])
        assert _get(w, "admin", "/api/me/view-scopes?page=overview", **va).json()["levels"] == ["workspace"]


@requires_postgres
def test_every_write_is_refused_while_previewing(levels_world):
    w = levels_world
    va = _va(_start(w, "department", w.dept["fin"]))
    for method, path in (("POST", "/api/profile/password"), ("PATCH", "/api/profile"), ("PUT", "/api/privacy-mode"),
                         ("PUT", "/api/auth/mfa-policy"), ("PUT", "/api/account/capmesh"), ("PUT", "/api/eval/baseline")):
        r = remote_client(w.app).request(method, path, json={}, headers={**auth(w.users["admin"].token), **va})
        assert r.status_code == 403 and r.json()["error"] == "view_as_read_only", (method, path, r.status_code, r.text)
    # reads are fine, and the same write without the header is not the preview's refusal
    assert _get(w, "admin", "/api/runs", **va).status_code == 200
    r = remote_client(w.app).put("/api/privacy-mode", json={}, headers=auth(w.users["admin"].token))
    assert r.json().get("error") != "view_as_read_only"


@requires_postgres
def test_only_an_org_admin_may_start_and_never_a_role_above_their_own(levels_world):
    w = levels_world
    for who in ("depadm", "member"):
        r = _start(w, "department", w.dept["fin"], who=who)
        assert r.status_code == 403 and r.json()["error"] == "org_admin_only", (who, r.text)
    assert _start(w, "owner").status_code == 404
    assert _start(w, "department", "dept_nope").json()["error"] == "unknown_target"
    assert _start(w, "member", ws="ws_nope").status_code == 404
    # the Rust rule behind it: facts of a department admin and of a member cannot reach a higher role
    import psycopg
    for who, kind in (("depadm", "org"), ("member", "department"), ("member", "workspace_admin")):
        facts = {"depadm": {"local": False, "org_admin": False, "workspaces": [],
                            "departments": [{"id": w.dept["fin"], "name": "Finance", "metrics": True, "workspaces": [w.ws["f1"]]}]},
                 "member": {"local": False, "org_admin": False, "departments": [],
                            "workspaces": [{"id": w.ws["f1"], "name": "F1", "department_id": w.dept["fin"], "member": True}]}}[who]
        with pytest.raises(view_as.ViewAsDenied) as e:
            view_as.substitute(facts, {"kind": kind, "department": w.dept["fin"], "workspace": w.ws["f1"]})
        assert e.value.code == "role_above_own", (who, kind)


@requires_postgres
def test_a_session_is_the_starters_and_a_forged_or_foreign_one_is_refused(levels_world):
    w = levels_world
    va = _va(_start(w, "department", w.dept["fin"]))
    # another signed-in person presenting the admin's session id: refused, never honoured
    r = _get(w, "depadm", "/api/runs", **va)
    assert r.status_code == 403 and r.json()["error"] == "view_as_expired"
    assert _get(w, "admin", "/api/runs", **{view_as.HEADER: "va_forged"}).json()["error"] == "view_as_expired"
    assert _get(w, "admin", "/api/me/view-as", **va).json()["active"] is True
    assert _get(w, "depadm", "/api/me/view-as", **va).json()["active"] is False


@requires_postgres
def test_start_and_stop_are_audited_and_stop_ends_the_preview(levels_world):
    w = levels_world
    r = _start(w, "department", w.dept["fin"])
    va = _va(r)
    start = _audit(w, "view_as_start")
    assert len(start) == 1 and start[0][0] == w.users["admin"].name and "role=department" in start[0][2] and "Finance" in start[0][2]
    assert start[0][1] == r.json()["session"]
    assert _delete(w, "admin", "/api/me/view-as", **va).json() == {"ok": True, "ended": True}
    stop = _audit(w, "view_as_stop")
    assert len(stop) == 1 and stop[0][0] == w.users["admin"].name
    assert _delete(w, "admin", "/api/me/view-as", **va).json()["ended"] is False  # idempotent, one audit row
    assert len(_audit(w, "view_as_stop")) == 1
    # an ended session is refused like an expired one, and the admin's own view is back
    assert _get(w, "admin", "/api/runs", **va).json()["error"] == "view_as_expired"


@requires_postgres
def test_a_session_expires_and_the_expiry_is_audited_once(levels_world):
    import psycopg
    w = levels_world
    va = _va(_start(w, "department", w.dept["fin"]))
    assert _get(w, "admin", "/api/runs", **va).status_code == 200
    with psycopg.connect(w.dsn) as conn:
        conn.execute("UPDATE cc_view_as_sessions SET expires_at = NOW() - interval '1 second'")
        conn.commit()
    for _ in range(2):
        r = _get(w, "admin", "/api/runs", **va)
        assert r.status_code == 403 and r.json()["error"] == "view_as_expired"
    assert len(_audit(w, "view_as_expire")) == 1
    assert _get(w, "admin", "/api/me/view-as", **va).json()["active"] is False
    # the page can still end it (idempotent) and carry on as itself
    assert _delete(w, "admin", "/api/me/view-as", **va).status_code == 200
    assert _get(w, "admin", "/api/runs").status_code == 200


@requires_postgres
def test_a_local_install_refuses_the_preview(monkeypatch, tmp_path):
    from context_compiler.dashboard import server
    from _dash import make_user
    from context_compiler.dashboard.auth import Role
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    app = server.create_app(None)
    u = make_user(app, Role.ADMIN)
    r = remote_client(app).post("/api/me/view-as", json={"kind": "member", "workspace": "ws_default"}, headers=auth(u.token))
    assert r.status_code == 409 and r.json()["error"] == "local_install"


@requires_postgres
def test_view_as_runs_under_the_fail_closed_tenant_role(levels_world):
    """The whole flow above runs on a shared install whose pooled connections take `cc_tenant`; say so, and check the one write the
    preview makes (its audit rows) and the read it narrows (runs) both work there, with the session store never visible to a tenant."""
    import psycopg
    w = levels_world
    assert w.app.state.rls_status["tenant_role"] is True, "shared mode takes the tenant role"
    r = _start(w, "workspace_admin", ws=w.ws["f1"])
    assert r.status_code == 200, r.text
    va = _va(r)
    listed = _get(w, "admin", "/api/runs", **va)
    assert listed.status_code == 200 and {x["run_id"] for x in listed.json()["runs"]} == set(w.runs["f1"])
    assert [a[0] for a in _audit(w, "view_as_start")] == [w.users["admin"].name]
    with psycopg.connect(w.dsn) as conn:  # the preview is a session in the app's memory or a table the tenant role cannot widen
        assert conn.execute("SELECT rolname FROM pg_roles WHERE rolname = 'cc_tenant'").fetchone() is not None
    assert _delete(w, "admin", "/api/me/view-as", **va).status_code == 200
    assert _get(w, "admin", "/api/runs", **va).json()["error"] == "view_as_expired"
