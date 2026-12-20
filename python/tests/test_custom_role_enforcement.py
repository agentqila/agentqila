"""Access plan C, enforcement: the live request path honours custom-role assignments. Rust decides (`delegated::decide`,
`decide`, `effective_access` through `_core`); the path only carries the person's assignment rows (custom_role_access).

The stack is the real one (AccessControl + ScopeGuard on a small FastAPI app that serves the delegated routes) over a
fake database: no Postgres. A person without membership reaches `GET /api/w/{ws}/summary` only when an assignment gives
`delegated.workspace.view` on that workspace, its department or the organization, under the org role's ceiling."""
from __future__ import annotations

import contextlib
import itertools
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.requests import Request  # noqa: E402

from context_compiler import (  # noqa: E402
    access_view, catalog, custom_role_access, custom_role_store as store, custom_roles_api, delegated_access,
    delegation, workspace_store)
from context_compiler.dashboard import access, permissions, scope  # noqa: E402
from context_compiler.dashboard.auth import create_token  # noqa: E402

RID = "crole_0123456789abcdef"
ORG = "org_default"
VIEW, ADMIN_ACTION = "delegated.workspace.view", "delegated.workspace.administer"

NODES = [{"id": ORG, "name": "Acme"}]
WORKSPACES = [{"id": "ws_1", "name": "One"}, {"id": "ws_2", "name": "Two"}, {"id": "ws_x", "name": "Other org"}]
LINEAGE = {"ws_1": {"org_id": ORG, "department_id": "dept_1", "workspace_id": "ws_1", "application_id": ""},
           "ws_2": {"org_id": ORG, "department_id": "dept_2", "workspace_id": "ws_2", "application_id": ""},
           "ws_x": {"org_id": "org_other", "department_id": "dept_x", "workspace_id": "ws_x", "application_id": ""}}
ROUTES = (  # (method, template, delegated action)
    ("GET", "/api/w/{workspace_id}/summary", VIEW),
    ("GET", "/api/w/{workspace_id}/members", VIEW),
    ("GET", "/api/w/{workspace_id}/department", VIEW),
    ("PUT", "/api/w/{workspace_id}/members/{principal_id}", ADMIN_ACTION),
    ("PUT", "/api/w/{workspace_id}/context-budgets", ADMIN_ACTION),
    ("PUT", "/api/w/{workspace_id}/responses-policy", ADMIN_ACTION),
)


def _row(node_kind, node, actions, role=RID, name="Reader", who=None):
    """A cc_role_assignments row joined to its role, as `facts_for` selects it."""
    level = node_kind
    return (role, who, node_kind, node, name, level, list(actions))


async def _reached(request: Request):
    return {"reached": True}


class World:
    """What the fake database holds, and what the tests change between requests."""

    def __init__(self):
        self.rows: dict = {}        # username -> [(role, node_kind, node, actions)]
        self.fail_assignments = False
        self.queries = 0
        self.audit: list = []

    def give(self, who, node_kind, node, actions, role=RID):
        """An assignment written through custom_roles_api (which invalidates the cache in this process)."""
        self.rows.setdefault(who, []).append((role, node_kind, node, list(actions)))
        custom_role_access.invalidate()

    def clear(self, who, invalidate=True):
        self.rows.pop(who, None)
        if invalidate:
            custom_role_access.invalidate()


class Conn:
    def __init__(self, w):
        self.w = w

    def rollback(self):
        pass

    def commit(self):
        pass

    @contextlib.contextmanager
    def transaction(self):
        yield

    def execute(self, sql, params=()):
        w = self.w
        if "cc_role_assignments" in sql:
            w.queries += 1
            if w.fail_assignments:
                raise RuntimeError("relation cc_role_assignments does not exist")
            ids = params[1]
            rows = [(r[0], who, r[1], r[2], "Reader", r[1], r[3]) for who in ids for r in w.rows.get(who, [])]
            return SimpleNamespace(fetchall=lambda: rows, fetchone=lambda: rows[0] if rows else None)
        if "SELECT gm.group_id" in sql:
            return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)
        if "FROM cc_workspaces WHERE org_id" in sql:
            return SimpleNamespace(fetchall=lambda: [("ws_x",)], fetchone=lambda: None)
        return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)


class Users:
    def session_revoked(self, token):
        return False  # a sign-out record (UserStore): none in this test

    def get_user(self, name):
        return SimpleNamespace(username=name, role=name.split("-", 1)[0], active=True, token_version=0)


@pytest.fixture()
def world(monkeypatch):
    w = World()
    custom_role_access.invalidate()
    clock = {"t": 1000.0}
    monkeypatch.setattr(custom_role_access, "_now", lambda: clock["t"])
    w.clock = clock

    class Pool:
        @contextlib.contextmanager
        def connection(self):
            yield Conn(w)

    class DB:
        read_only = False
        _pool = Pool()

        def log_audit(self, action, resource, *a, actor="", detail="", **k):
            w.audit.append((action, resource, actor, detail))

    snap = catalog.snapshot("shared", NODES, 1, workspaces=[{**x, "status": "active"} for x in WORKSPACES], bindings=[])

    class Cache:
        def get(self, conn):
            return snap

    monkeypatch.setattr(workspace_store, "principal_facts", lambda conn, sub: {
        "kind": "user", "status": "active", "groups": [], "grants": [], "memberships": []})
    monkeypatch.setattr(delegation, "delegated_scopes", lambda conn, sub: {
        "department_admin": [], "application_owner": [], "auditor": {"org": False, "departments": []}})
    monkeypatch.setattr(delegated_access, "workspace_lineage", lambda conn, ws: LINEAGE.get(ws))

    app = FastAPI()
    for method, path, _ in ROUTES:
        app.add_api_route(path, _reached, methods=[method])
    app.add_api_route("/api/w/{workspace_id}/resource-use", _reached, methods=["GET"])
    app.add_middleware(scope.ScopeGuard, routes_app=app, mode="shared", get_db=lambda: DB(), cache=Cache())
    app.add_middleware(access.AccessControl, routes_app=app, users=Users(), bind_host="0.0.0.0", delegated=True,
                       rate_limit_per_min=10 ** 9)
    w.client = TestClient(app, raise_server_exceptions=False, base_url="http://dash.example:8741",
                          client=("203.0.113.7", 50000))
    return w


def _call(w, who, method, template, ws):
    path = template.format(workspace_id=ws, principal_id="someone")
    r = w.client.request(method, path, headers={"Authorization": "Bearer " + create_token(who, who.split("-", 1)[0])})
    return r.status_code


def _get(w, who, ws="ws_1", path="/api/w/{workspace_id}/summary"):
    return _call(w, who, "GET", path, ws)


# --- the route-level path -------------------------------------------------------------------------------------------

def test_a_custom_role_opens_a_route_the_built_in_role_refused(world):
    assert _get(world, "viewer-p") == 404, "no membership, no assignment: not found"
    world.give("viewer-p", "workspace", "ws_1", [VIEW])
    assert _get(world, "viewer-p") == 200
    assert _get(world, "viewer-q") == 404, "a person without the assignment still gets the refusal"
    assert world.audit and world.audit[-1][0] == "delegated_allow", "an allow is audited like every delegated allow"


def test_removing_the_assignment_takes_effect_on_the_next_request_in_process(world):
    world.give("viewer-p", "workspace", "ws_1", [VIEW])
    assert _get(world, "viewer-p") == 200
    world.clear("viewer-p", invalidate=False)  # a row removed by another process: the cached answer stands ...
    assert _get(world, "viewer-p") == 200
    custom_role_access.invalidate()  # ... custom_roles_api does this in-process on every assignment/role write
    assert _get(world, "viewer-p") == 404


def test_the_api_invalidates_on_every_write(monkeypatch):
    seen = []
    monkeypatch.setattr(custom_role_access, "invalidate", lambda: seen.append(1))

    class C:
        def execute(self, sql, params=()):  # the epoch bump asks whether the workspace tables exist: not in this fake
            return SimpleNamespace(fetchone=lambda: (None,), fetchall=lambda: [])

        def commit(self):
            pass

        def rollback(self):
            pass

    class Pool:
        @contextlib.contextmanager
        def connection(self):
            yield C()

    app = FastAPI()
    monkeypatch.setattr(custom_roles_api, "_principal_dict", lambda: {"sub": "root", "role": "admin"})
    app.state.install_mode = "shared"
    custom_roles_api.register_routes(app, lambda: SimpleNamespace(_pool=Pool(), read_only=False),
                                     lambda *a, **k: _noop(), strict_audit=lambda *a, **k: _noop())
    monkeypatch.setattr(store, "get_assignment", lambda c, o, a: {"role_id": RID, "principal_id": "p", "node_kind": "org",
                                                                   "node_id": ORG})
    monkeypatch.setattr(store, "remove_assignment", lambda c, o, a: True)
    monkeypatch.setattr(store, "org_world", lambda c, o, admins, **kw: {"org": [{"id": "root", "org_admin": True}]})  # lockout world
    c = TestClient(app)
    assert c.delete("/api/account/role-assignments/asg_" + "0" * 24).status_code == 200
    assert seen, "a removal drops the cached assignments at once"


async def _noop():
    return None


def test_the_ttl_bounds_the_staleness_of_a_change_made_elsewhere(world):
    world.give("viewer-p", "workspace", "ws_1", [VIEW])
    assert _get(world, "viewer-p") == 200
    n = world.queries
    assert _get(world, "viewer-p") == 200 and world.queries == n, "reused inside the TTL"
    world.clear("viewer-p", invalidate=False)
    world.clock["t"] += custom_role_access.TTL_SECONDS + 0.1
    assert _get(world, "viewer-p") == 404 and world.queries == n + 1, "re-read after the TTL"


def test_one_load_per_request(world):
    world.give("viewer-p", "workspace", "ws_1", [VIEW])
    state = SimpleNamespace()
    conn = Conn(world)
    for _ in range(3):
        assert custom_role_access.assignments_for(conn, {"sub": "viewer-p"}, state)
    assert world.queries == 1
    custom_role_access.invalidate()
    assert custom_role_access.assignments_for(conn, {"sub": "viewer-p"}, state), "the request's own copy stands"
    assert world.queries == 1


def test_an_assignment_at_one_workspace_opens_neither_another_workspace_nor_another_org(world):
    world.give("viewer-p", "workspace", "ws_1", [VIEW])
    assert _get(world, "viewer-p", "ws_1") == 200
    assert _get(world, "viewer-p", "ws_2") == 404
    assert _get(world, "viewer-p", "ws_x") == 404
    world.give("operator-o", "org", ORG, [VIEW])
    assert _get(world, "operator-o", "ws_1") == 200 and _get(world, "operator-o", "ws_2") == 200
    assert _get(world, "operator-o", "ws_x") == 404, "an org-level role is the organization's, not another org's"
    world.give("operator-d", "department", "dept_1", [VIEW])
    assert _get(world, "operator-d", "ws_1") == 200 and _get(world, "operator-d", "ws_2") == 404


def test_the_org_role_ceiling_still_caps_it(world):
    world.give("viewer-p", "workspace", "ws_1", [VIEW, ADMIN_ACTION])
    assert _get(world, "viewer-p") == 200
    assert _call(world, "viewer-p", "PUT", "/api/w/{workspace_id}/context-budgets", "ws_1") in (403, 404), \
        "a viewer's custom role never writes"
    assert _call(world, "viewer-p", "PUT", "/api/w/{workspace_id}/members/{principal_id}", "ws_1") in (403, 404)
    world.give("operator-p", "workspace", "ws_1", [VIEW, ADMIN_ACTION])
    assert _call(world, "operator-p", "PUT", "/api/w/{workspace_id}/context-budgets", "ws_1") in (403, 404), \
        "an operator is under manage as well"


def test_routes_without_a_delegated_action_and_content_stay_denied(world):
    world.give("viewer-p", "workspace", "ws_1", [VIEW, "content", "delegated.content.read", "run.debug.list_content",
                                                  "read", "token"])  # a hand-edited row: Rust drops the content
    assert _get(world, "viewer-p", "ws_1", "/api/w/{workspace_id}/resource-use") == 404, \
        "a route the registry maps to no delegated action is not opened by a custom role"
    assert _get(world, "viewer-p", "ws_1") == 200
    ask = delegation.decide({"sub": "viewer-p", "role": "viewer", "org_id": ORG, "scopes": {
        "custom": [{"role": RID, "name": "x", "level": "workspace", "node": "ws_1",
                    "actions": ["delegated.content.read"]}]}}, "delegated.content.read", LINEAGE["ws_1"])
    assert ask["allowed"] is False


def test_a_loader_failure_decides_without_assignments_and_never_crashes(world):
    world.give("viewer-p", "workspace", "ws_1", [VIEW])
    world.fail_assignments = True
    assert _get(world, "viewer-p") == 404, "built-in decision (no membership), not a 500"
    world.give("admin-a", "org", ORG, [VIEW])
    assert _get(world, "admin-a") == 200, "built-in grants still apply"
    custom_role_access.invalidate()
    world.fail_assignments = False
    assert _get(world, "viewer-p") == 200, "and the next request, once readable, honours it"


def test_a_failing_load_is_an_empty_list_not_an_exception():
    class Boom:
        def execute(self, *a, **k):
            raise RuntimeError("down")
    custom_role_access.invalidate()
    assert custom_role_access.assignments_for(Boom(), {"sub": "u"}) == []
    assert custom_role_access.assignments_for(Boom(), {}) == []
    assert custom_role_access.assignments_for(None, {"sub": "v"}) == []


# --- the built-in matrix does not move ------------------------------------------------------------------------------

def test_built_in_roles_decide_the_same_with_or_without_assignments_on_the_dashboard_surface():
    """The coarse ROUTE_PERMISSIONS gate (`permissions.allowed(role, action)`) is the dashboard surface: a custom role
    can add nothing there, because Rust only lets an assignment hold what the ceiling already allows. The golden
    role x route matrix (test_access_matrix) therefore stays identical for anonymous, viewer, operator and admin."""
    every = [a["id"] for a in permissions.registry() if not a["id"].startswith("delegated.")]
    assert every
    for role in ("viewer", "operator", "admin", "custodian", "pusher", "nobody"):
        mine = {"role": role, "custom": [{"role": RID, "name": "x", "level": "org", "node": ORG, "actions": every}]}
        for action in every:
            plain = permissions.decide({"role": role}, action, resource={"id": "", "scope": [ORG]})["allowed"]
            with_role = permissions.decide(mine, action, resource={"id": "", "scope": [ORG]})["allowed"]
            assert plain == with_role, (role, action)


# --- equivalence with effective access -------------------------------------------------------------------------------

ASSIGN_SETS = {
    "none": [],
    "wsview": [("workspace", "ws_1", [VIEW])],
    "wsboth": [("workspace", "ws_1", [VIEW, ADMIN_ACTION])],
    "dept": [("department", "dept_1", [VIEW])],
    "org": [("org", ORG, [VIEW, ADMIN_ACTION])],
}


def _effective(role, assigns):
    facts = {"op": "effective_access", "sub": "x", "org": {"id": ORG, "name": "Acme"}, "org_role": role, "nodes": NODES,
             "departments": [{"id": "dept_1", "name": "D1"}, {"id": "dept_2", "name": "D2"}],
             "workspaces": [{"id": "ws_1", "name": "One", "department_id": "dept_1"},
                            {"id": "ws_2", "name": "Two", "department_id": "dept_2"}],
             "custom_roles": [{"role": RID, "name": "Reader", "level": k, "node": n, "actions": a, "via": "manual"}
                              for k, n, a in assigns]}
    out = access_view._call(facts)
    assert out is not None
    return {n["id"]: set(n["actions"]) for n in out["nodes"]}


def test_what_effective_access_allows_is_what_the_live_gate_allows(world):
    pairs = 0
    for role, key in itertools.product(("viewer", "operator", "admin"), ASSIGN_SETS):
        who = f"{role}-{key}"
        for kind, node, actions in ASSIGN_SETS[key]:
            world.give(who, kind, node, actions)
        eff = _effective(role, ASSIGN_SETS[key])
        for ws in ("ws_1", "ws_2", "ws_x"):
            for method, template, action in ROUTES:
                want = action in eff.get(ws, set())  # ws_x is another organization's: no node, never allowed
                got = _call(world, who, method, template, ws) == 200
                assert got == want, (role, key, ws, method, template, got, want)
                pairs += 1
    assert pairs >= 30
