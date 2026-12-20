"""Who may act on which compliance scope: the decision is the Rust scope rule the access reviews use (`cc_catalog::access_reviews`), asked
through `access_review_store.create_check`. A workspace admin acts on their workspace, a department admin on their department and its
workspaces, nobody on a scope they do not administer, and only an organization admin on the organization (the handler checks that case
before this rule). No database."""
from __future__ import annotations

from context_compiler import access_review_store as ars


def actor(**k):
    return {"sub": "u", "org_admin": False, "department_admin": [], "workspace_admin": [], **k}


def allowed(who, kind, sid, dept=""):
    return bool(ars.create_check(who, {"kind": kind, "id": sid, "department_id": dept}, "compliance", [])["allowed"])


def test_a_workspace_admin_acts_on_their_own_workspace_only():
    w = actor(workspace_admin=["ws_1"])
    assert allowed(w, "workspace", "ws_1")
    assert not allowed(w, "workspace", "ws_2")
    assert not allowed(w, "org", "org_default")
    assert not allowed(w, "department", "dep_a")


def test_a_department_admin_acts_on_the_department_and_its_workspaces():
    d = actor(department_admin=["dep_a"])
    assert allowed(d, "department", "dep_a")
    assert allowed(d, "workspace", "ws_9", dept="dep_a")
    assert not allowed(d, "department", "dep_b")
    assert not allowed(d, "workspace", "ws_9", dept="dep_b")
    assert not allowed(d, "org", "org_default")


def test_nobody_else_acts_on_anything():
    n = actor()
    for kind, sid in (("workspace", "ws_1"), ("department", "dep_a"), ("org", "org_default")):
        assert not allowed(n, kind, sid)
