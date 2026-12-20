"""The Get started checklist (onboarding_api.py): Rust owns the rules (tested in cc-policy::onboarding); these tests prove the thin route
serves them per role, keeps each person's progress in their own preferences, and refuses what the core refuses."""
from __future__ import annotations

import pytest

fastapi = pytest.importorskip("fastapi")

from context_compiler import onboarding_api as ob  # noqa: E402
from context_compiler.dashboard import access, scope, server  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402
from test_password_reset import FakeDB  # noqa: E402


class DB(FakeDB):
    def local_workspaces_upgrade(self, users):
        return None


@pytest.fixture
def app(monkeypatch):
    FakeDB.audit, FakeDB.fail_audit = [], False
    monkeypatch.setattr(server, "_get_db", lambda dsn: DB())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return server.create_app("")


def test_core_wrappers_and_lists():
    v = ob.evaluate(False, {}, {}, True)
    assert v["ok"] and v["total"] == 3 and v["show_banner"] is True
    assert ob.apply(False, {}, {"action": "done", "step": "model"})["ok"] is False
    assert access.ROUTE_PERMISSIONS[("GET", "/api/onboarding")] == "read" and scope.ROUTE_SCOPES[("POST", "/api/onboarding")] == scope.GLOBAL


def test_name_your_organization_step_is_shared_admin_only_and_done_when_named():
    def org_step(admin, facts):
        return next((s for s in ob.evaluate(admin, facts, {}, True)["steps"] if s["id"] == "org_name"), None)
    assert org_step(True, {"shared": True, "org_name": "Organization"})["state"] == "todo"
    assert org_step(True, {"shared": True, "org_name": "Acme"})["state"] == "done"
    assert org_step(True, {"shared": True})["checked"] is False
    assert org_step(True, {"shared": False, "org_name": "Acme"}) is None and org_step(False, {"shared": True, "org_name": "Acme"}) is None


def test_checklist_is_per_role_and_progress_is_the_persons_own(app):
    c = remote_client(app)
    admin, viewer = make_user(app, "admin"), make_user(app, "viewer")
    a = c.get("/api/onboarding", headers=auth(admin.token)).json()
    v = c.get("/api/onboarding", headers=auth(viewer.token)).json()
    assert a["role"] == "admin" and a["total"] == 6 and v["role"] == "user" and v["total"] == 3
    # skip and mark done are saved for that person only
    r = c.post("/api/onboarding", headers=auth(admin.token), json={"action": "skip", "step": "model"})
    assert r.status_code == 200 and next(s for s in r.json()["steps"] if s["id"] == "model")["state"] == "skipped"
    assert next(s for s in c.get("/api/onboarding", headers=auth(admin.token)).json()["steps"] if s["id"] == "model")["state"] == "skipped"
    other = make_user(app, "admin")
    assert next(s for s in c.get("/api/onboarding", headers=auth(other.token)).json()["steps"] if s["id"] == "model")["state"] == "todo"
    # dismiss hides the banner, resume brings it back
    assert c.post("/api/onboarding", headers=auth(viewer.token), json={"action": "dismiss"}).json()["show_banner"] is False
    assert c.post("/api/onboarding", headers=auth(viewer.token), json={"action": "resume"}).json()["show_banner"] is True
    # the core's refusals
    assert c.post("/api/onboarding", headers=auth(viewer.token), json={"action": "done", "step": "model"}).status_code == 422
    assert c.post("/api/onboarding", headers=auth(admin.token), json={"action": "nope"}).status_code == 422
    assert c.post("/api/onboarding", headers=auth(admin.token), json=[1]).status_code == 400
    # the progress sits in the person's own preferences and never shows in the profile's preference list
    assert "onboarding" in app.state.users.get_user(admin.name).prefs
    assert "onboarding" not in c.get("/api/profile", headers=auth(admin.token)).json()["preferences"]


def test_unauthenticated_is_refused(app):
    c = remote_client(app)
    assert c.get("/api/onboarding").status_code == 401 and c.post("/api/onboarding", json={"action": "dismiss"}).status_code == 401
