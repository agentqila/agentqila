"""Access control slice A1: the route table names registered actions, the registry (Rust) holds what each role may do,
the UI list comes from the core, and no new Python code compares a role string."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")

from context_compiler.dashboard import permissions  # noqa: E402
from context_compiler.dashboard.access import PUBLIC, ROUTE_PERMISSIONS, RUNTIME  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402

# the dashboard permission table as it was before the registry (auth.Role.PERMISSIONS): the independent record
HISTORIC = {
    "admin": {"read", "content", "write", "delete", "export", "config", "users", "audit", "restore", "push", "token"},
    "operator": {"read", "content", "write", "export", "token"},
    "viewer": {"read", "token"},
    "pusher": {"push"},
}
COARSE = set().union(*HISTORIC.values())


def test_every_route_names_a_registered_action():
    ids = {a["id"] for a in permissions.registry()}
    assert ids and {PUBLIC, RUNTIME} <= ids
    unregistered = {(k, v) for k, v in ROUTE_PERMISSIONS.items() if v not in ids}
    assert not unregistered, sorted(unregistered)[:5]


def test_the_registry_gives_each_role_exactly_the_historic_coarse_permissions():
    for role, held in HISTORIC.items():
        assert Role.PERMISSIONS[role] & COARSE == held, role
        for perm in COARSE:
            assert Role.has_permission(role, perm) == (perm in held), (role, perm)
    assert not Role.has_permission("nobody", "read") and Role.PERMISSIONS.get("nobody") is None


def test_finer_ids_refuse_under_their_coarse_name():
    assert permissions.label("session.stop") == "write" and permissions.label("grants.manage") == "users"
    assert permissions.label("config") == "config" and permissions.label("not-registered") == "not-registered"


def test_debug_actions_follow_the_ceilings_and_no_debug_role_exists():
    held = {r: permissions.permissions_for(r) for r in HISTORIC}
    assert "run.debug.list" in held["viewer"] and "run.debug.list_content" not in held["viewer"]
    assert {"run.debug.list", "run.debug.list_content"} <= held["operator"] and "run.debug.control" not in held["operator"]
    assert "run.debug.control" in held["admin"] and not any(a.startswith("run.debug") for a in held["pusher"])
    # the roles are the historic three, the pusher and the custodian (re-identification release only: no debug action)
    assert set(Role.PERMISSIONS) == {"admin", "operator", "viewer", "pusher", "custodian"}
    assert not any(a.startswith("run.debug") for a in permissions.permissions_for("custodian"))


def test_effective_permissions_at_a_node_come_from_the_core():
    nodes = [{"id": "org_default", "name": "Acme"}, {"id": "cat_fin", "parent": "org_default", "name": "Fin"},
             {"id": "ns_pay", "parent": "cat_fin", "name": "Pay"}]
    who = {"sub": "ann", "role": "operator", "grants": [{"scope": "cat_fin", "privilege": "content"}]}
    ctx = {"mode": "shared"}
    got = permissions.effective_permissions(who, resource={"id": "ns_pay"}, context=ctx, nodes=nodes)
    assert got == ["run.debug.list", "run.debug.list_content"]
    assert permissions.effective_permissions({**who, "grants": []}, resource={"id": "ns_pay"}, context=ctx, nodes=nodes) == []


# Dashboard-role comparisons that existed before the registry (file -> count). Slice A1 freezes them: a new one fails
# this gate (name an action and call permissions.allowed / the core's decide instead); removing one lowers the count.
BASELINE = {
    "a2a_gateway_api.py": 1,
    "dashboard/auth.py": 4,  # the last-admin invariant and the user-store admin list
    "dashboard/server.py": 1,
    "identity_admin_api.py": 2,
    "idp_store.py": 1,
    "mcp_gateway_api.py": 1,
    "rls.py": 1,
    "tool_access_api.py": 1,
    "workspace_api.py": 2,
}
ROLE_CMP = re.compile(r"""(?:\.get\(["']role["']\)|\.role|\[["']role["']\]|\brole)\s*(?:==|!=)\s*(?:["'](?:admin|operator|viewer)["']|Role\.\w+)""")


def test_no_new_role_string_comparison_in_python():
    root = Path(__file__).resolve().parents[1] / "context_compiler"
    found = {}
    for f in root.rglob("*.py"):
        rel = f.relative_to(root).as_posix()
        if rel == "dashboard/access.py":
            continue
        n = len(ROLE_CMP.findall(f.read_text(encoding="utf-8")))
        if n:
            found[rel] = n
    grown = {k: (v, BASELINE.get(k, 0)) for k, v in found.items() if v > BASELINE.get(k, 0)}
    assert not grown, f"new role comparisons (found, allowed): {grown}"
    assert "dashboard/access.py" not in found
    access = (root / "dashboard" / "access.py").read_text(encoding="utf-8")
    assert not ROLE_CMP.search(access), "access.py decides through the core, it never compares a role"


def test_the_permissions_route_lists_what_the_role_holds():
    import contextlib

    from fastapi.testclient import TestClient  # noqa: F401
    from context_compiler.dashboard import server
    from _dash import AlertJobsStub, auth, make_user, remote_client

    class _Pool:
        @contextlib.contextmanager
        def connection(self):
            yield None

    class FakeDB(AlertJobsStub):
        read_only = False
        _pool = _Pool()

        def reap_stale_spans(self, *a, **k):
            return 0

    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(server, "_get_db", lambda dsn: FakeDB())
        mp.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app("")
        c = remote_client(app)
        assert c.get("/api/auth/permissions").status_code == 401
        for role in ("viewer", "operator", "admin"):
            u = make_user(app, role)
            r = c.get("/api/auth/permissions", headers=auth(u.token))
            assert r.status_code == 200 and r.json()["role"] == role
            assert set(r.json()["permissions"]) == set(permissions.permissions_for(role))
        # the old /api/auth/me answer is unchanged
        u = make_user(app, "viewer")
        assert c.get("/api/auth/me", headers=auth(u.token)).json() == {"authenticated": True, "username": u.name,
                                                                        "role": "viewer"}
    finally:
        mp.undo()


def test_org_admin_pins_the_old_role_string_outcomes():
    # Sites that once compared role == "admin" (scope, admin_users, access_reviews_api, workspace_store) now ask the core;
    # the outcome per role is unchanged: admin only (never operator, viewer, custodian, blank or unknown).
    from context_compiler import admin_users
    from context_compiler.dashboard import permissions, scope
    got = {r: permissions.org_admin(r) for r in ("admin", "operator", "viewer", "custodian", "", "None", "root")}
    assert got == {"admin": True, "operator": False, "viewer": False, "custodian": False, "": False, "None": False, "root": False}
    assert scope._local_ws_admin({"role": "admin"}) is True
    assert scope._local_ws_admin({"role": "operator"}) is False
    assert scope._local_ws_admin({"role": None}) is False
    rows = [{"kind": "person", "local": True, "active": a, "role": r, "managed": False, "source": "local", "mfa": True, "last_sign_in": 1}
            for r, a in (("admin", True), ("admin", False), ("viewer", True), ("operator", True))]
    assert admin_users.summarize(rows)["admins"] == 1
