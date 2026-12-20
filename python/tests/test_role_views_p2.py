"""Role-based views P2 (resolve and enforce) and P5 (preview), through the real stack: AccessControl + ScopeGuard on a small
FastAPI app over a fake database (no Postgres), with the Rust core answering every decision (`view_resolve`, `view_gate`).

What is proved here:
- Flag OFF: nothing changes for anyone (statuses identical, `/api/me/view` is the presets' view, no header, no audit).
- Flag ON, a person narrowed by a custom role: routes outside the role answer 403 `capability_required` + the capability
  id; a role without `runs.view_rows` is treated as aggregate-only (403 `aggregate_only`) on the existing route list,
  the custodian exemption kept; an assignment on another workspace narrows nothing; an org admin is never narrowed.
- Visible iff allowed: for every preset the nav pages `/api/me/view` shows are exactly the probe routes that answer 2xx;
  every other probe answers 403/404. With the flag ON a preset's statuses equal the flag-OFF ones (0 diffs).
- Preview: admin INTERSECT role, read-only (`preview_read_only`), honoured only for a holder of `roles.manage`
  (otherwise ignored and audited `role_denied`), `role_preview` audited once per start, `/api/me/view` answers for the
  previewed role.
- Widget metric capability (`capability_required`), `X-CC-Epoch` header.
"""
from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import (  # noqa: E402
    catalog, custom_role_access, custom_role_store, delegated_access, delegation, role_view, role_view_api, widgets_api,
    workspace_store)
from context_compiler.dashboard import access, scope  # noqa: E402
from context_compiler.dashboard.auth import create_token  # noqa: E402

ORG = "org_default"
RID = "crole_0123456789abcdef"
NODES = [{"id": ORG, "name": "Acme"}]
WORKSPACES = [{"id": "ws_1", "name": "One"}, {"id": "ws_2", "name": "Two"}]

FINANCE = {"role": RID, "name": "Finance reviewer", "level": "workspace", "node": "ws_1",
           "capabilities": ["overview.view", "cost.view_totals"], "legacy_actions": [], "profile": {"landing": "cost"}}

#: (page key, method, route, org-wide) probes: a page is visible iff its probe route is reachable (the stub handler
#: answers 200). An org-wide page (scope class `org`) is visible but DISABLED for a person without an org-wide view (the
#: shell's `orgWide` rule, unchanged): its route answers 403 `org_wide_view`, which is a refusal, never a 200.
PROBES = (
    ("overview", "GET", "/api/overview", False),
    ("runs", "GET", "/api/runs", False),
    ("incidents", "GET", "/api/incidents", True),
    ("agents", "GET", "/api/agents", True),
    ("audit", "GET", "/api/audit", False),
    ("settings", "GET", "/api/settings/instance", False),
    ("account", "GET", "/api/admin/users", False),
)
WRITE = ("POST", "/api/findings/k1/action")           # action `write` (workspace class): operator and admin hold it, no capability gives it
DEBUG = ("GET", "/v1/debug/paused")                   # action `run.debug.list`: capability `debug.inspect`
CONFIG_WRITE = ("PUT", "/api/guard/settings/org")     # action `config`
TEMPLATES = {"/api/findings/k1/action": "/api/findings/{key}/action", "/api/guard/settings/org": "/api/guard/settings/{scope}"}


async def _reached(request=None):
    return {"reached": True}


class World:
    def __init__(self):
        self.flag = False
        self.view_rows: dict = {}
        self.audit: list = []
        self.roles: dict = {}


class Conn:
    def rollback(self):
        pass

    def commit(self):
        pass

    @contextlib.contextmanager
    def transaction(self):
        yield

    def execute(self, sql, params=()):
        if "cc_auth_meta" in sql:
            return SimpleNamespace(fetchone=lambda: (7,), fetchall=lambda: [])
        if "FROM cc_workspaces WHERE org_id" in sql:
            return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)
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
    role_view.reset_audit_state()
    role_view.forget_epoch()
    monkeypatch.setattr(role_view, "enabled", lambda: w.flag)
    monkeypatch.setattr(custom_role_access, "view_assignments_for",
                        lambda conn, principal: [dict(r) for r in w.view_rows.get(principal["sub"], [])])
    monkeypatch.setattr(custom_role_store, "get_role", lambda conn, org, rid: w.roles.get(rid))

    class Pool:
        @contextlib.contextmanager
        def connection(self):
            yield Conn()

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
    monkeypatch.setattr(delegated_access, "workspace_lineage", lambda conn, ws: None)

    app = FastAPI()
    for _, method, path, _ow in PROBES:
        app.add_api_route(path, _reached, methods=[method])
    for method, path in (WRITE, DEBUG, CONFIG_WRITE):
        app.add_api_route(TEMPLATES.get(path, path), _reached, methods=[method])
    role_view_api.register_routes(app, lambda: DB())
    app.add_middleware(scope.ScopeGuard, routes_app=app, mode="shared", get_db=lambda: DB(), cache=Cache())
    app.add_middleware(access.AccessControl, routes_app=app, users=Users(), bind_host="0.0.0.0", delegated=True,
                       rate_limit_per_min=10 ** 9)
    w.client = TestClient(app, raise_server_exceptions=False, base_url="http://dash.example:8741",
                          client=("203.0.113.7", 50000))
    return w


def hdr(who, **extra):
    return {"Authorization": "Bearer " + create_token(who, who.split("-", 1)[0]), "X-CC-Workspace": "ws_1", **extra}


def call(w, who, method, path, **extra):
    return w.client.request(method, path, headers=hdr(who, **extra))


def view(w, who, **extra):
    r = call(w, who, "GET", "/api/me/view", **extra)
    assert r.status_code == 200, r.text
    return r.json()


def give(w, who, role=None):
    w.view_rows[who] = [dict(role or FINANCE)]
    custom_role_access.invalidate()


# --- flag OFF: nothing changes ---------------------------------------------------------------------------------------

def test_flag_off_a_custom_holder_is_not_narrowed_and_the_view_is_the_presets(world):
    give(world, "operator-fin")
    assert call(world, "operator-fin", *WRITE).status_code == 200
    assert call(world, "operator-fin", "GET", "/api/runs").status_code == 200
    r = call(world, "operator-fin", "GET", "/api/overview")
    assert r.status_code == 200 and "x-cc-epoch" not in r.headers, "no epoch header with the flag off"
    v = view(world, "operator-fin")
    assert v["role_views"] is False and v["restricted"] is False and v["preview"] is None
    assert v["roles"] == [{"id": "operator", "kind": "preset", "source": "org-role"}], "the custom role is ignored"
    assert view(world, "operator-fin") == {**view(world, "operator-other"), "sub": "operator-fin"}
    assert world.audit == []


def test_flag_off_the_preview_header_is_ignored_and_writes_pass(world):
    r = call(world, "admin-a", *WRITE, **{"X-CC-Preview-Role": "viewer"})
    assert r.status_code == 200 and world.audit == []
    assert view(world, "admin-a", **{"X-CC-Preview-Role": "viewer"})["preview"] is None


# --- flag ON: a person narrowed by a custom role ----------------------------------------------------------------------

def test_a_narrowed_person_is_refused_outside_the_role_with_the_capability_id(world):
    world.flag = True
    give(world, "operator-fin")
    assert call(world, "operator-fin", "GET", "/api/overview").status_code == 200
    r = call(world, "operator-fin", *DEBUG)
    assert r.status_code == 403 and r.json() == {"error": "capability_required", "capability": "debug.inspect"}
    r = call(world, "operator-fin", *WRITE)
    assert r.status_code == 403 and r.json() == {"error": "capability_required", "capability": ""}, "no capability gives `write`"
    assert r.headers["x-cc-epoch"] == "7"
    # the same person without the assignment keeps today's access
    assert call(world, "operator-other", *WRITE).status_code == 200


def test_the_view_of_a_narrowed_person_is_the_roles(world):
    world.flag = True
    give(world, "operator-fin")
    v = view(world, "operator-fin")
    assert v["role_views"] is True and v["restricted"] is True
    assert v["capabilities"] == ["overview.view", "cost.view_totals"]
    assert v["pages"] == ["overview", "cost", "control-tower"] and v["landing"] == "cost"
    assert v["data_depth"] == "totals" and v["aggregate_only"] is True
    assert v["epoch"] == 7 and v["workspace"] == "ws_1"
    assert [g["id"] for g in v["nav"]["groups"]] == ["observe", "govern", "connect"]
    assert set(v) >= {"ok", "role_views", "sub", "workspace", "epoch", "org_role", "roles", "capabilities", "actions",
                      "data_depth", "aggregate_only", "restricted", "pages", "profile", "nav", "landing", "preview"}


def test_an_assignment_on_another_workspace_narrows_nothing(world):
    world.flag = True
    give(world, "operator-fin", {**FINANCE, "node": "ws_2"})
    assert call(world, "operator-fin", *WRITE, **{"X-CC-Workspace": "ws_1"}).status_code == 200
    assert call(world, "operator-fin", *WRITE, **{"X-CC-Workspace": "ws_2"}).status_code == 403


def test_an_org_admin_is_never_narrowed(world):
    world.flag = True
    give(world, "admin-a")
    assert call(world, "admin-a", *WRITE).status_code == 200
    assert call(world, "admin-a", "GET", "/api/runs").status_code == 200
    v = view(world, "admin-a")
    assert v["restricted"] is False and v["pages"][-1] == "r1-admin"


# --- role-driven aggregate depth (T2.3) ------------------------------------------------------------------------------

def test_a_role_without_run_rows_is_aggregate_only_on_the_existing_route_list(world):
    world.flag = True
    give(world, "operator-fin")
    r = call(world, "operator-fin", "GET", "/api/runs")
    assert r.status_code == 403 and r.json() == {"error": "aggregate_only"}
    assert call(world, "operator-fin", "GET", "/api/overview", **{}).status_code == 200
    # a scope parameter turns an otherwise aggregate route into a run view: refused too
    assert call(world, "operator-fin", "GET", "/api/overview?run=abc").status_code == 403
    # with run rows the same route is open
    give(world, "operator-fin", {**FINANCE, "capabilities": ["overview.view", "runs.view_rows"]})
    assert call(world, "operator-fin", "GET", "/api/runs").status_code == 200


def test_the_custodian_exemption_is_kept(world, monkeypatch):
    world.flag = True
    give(world, "operator-fin")
    monkeypatch.setattr(scope, "is_custodian", lambda request, workspace: True)
    assert call(world, "operator-fin", "GET", "/api/runs").status_code == 200


# --- visible iff allowed, and 0 diffs flag off / on for presets (T2.5) ---------------------------------------------------

def _statuses(w, who):
    return {(m, p): call(w, who, m, p).status_code for _, m, p, _ow in PROBES}


@pytest.mark.parametrize("role", ["admin", "operator", "viewer", "custodian"])
def test_visible_iff_allowed_for_presets_and_flag_on_equals_flag_off(world, role):
    who = f"{role}-p"
    world.flag = False
    off = _statuses(world, who)
    world.flag = True
    on = _statuses(world, who)
    assert on == off, "a preset's access is identical with the flag on"
    if role == "custodian":
        pages = []  # no `read`: no /api/me/view for a custodian, no pages
        assert call(world, who, "GET", "/api/me/view").status_code == 403
    else:
        pages = view(world, who)["pages"]
    for page, m, p, org_wide in PROBES:
        reachable = on[(m, p)] == 200
        shown = page in pages
        assert reachable <= shown, f"{role}: {m} {p} answers 200 but the page {page} is hidden"
        assert shown <= (reachable or org_wide), f"{role}: page {page} is visible but {m} {p} -> {on[(m, p)]}"
        if not reachable:
            assert on[(m, p)] in (403, 404), f"{role}: {p} answered {on[(m, p)]}, never a 200 with nothing"


def test_a_narrowed_role_shows_exactly_the_pages_it_reaches(world):
    world.flag = True
    give(world, "operator-fin")
    pages = view(world, "operator-fin")["pages"]
    for page, m, p, org_wide in PROBES:
        status = call(world, "operator-fin", m, p).status_code
        if page in pages:
            assert status == 200 or org_wide, f"{page} is in the nav but {p} answered {status}"
        else:
            assert status in (403, 404), f"{page} is hidden but {p} answered {status}"


# --- preview (P5) --------------------------------------------------------------------------------------------------------

def test_a_preview_of_a_preset_equals_that_presets_own_view(world):
    world.flag = True
    pv = view(world, "admin-a", **{"X-CC-Preview-Role": "viewer"})
    own = view(world, "viewer-v")
    assert pv["preview"]["honoured"] is True and pv["preview"]["role"] == "viewer"
    for k in ("pages", "nav", "landing", "actions", "capabilities", "profile", "data_depth"):
        assert pv[k] == own[k], k
    assert pv["restricted"] is True


def test_a_preview_is_read_only(world):
    world.flag = True
    h = {"X-CC-Preview-Role": "viewer"}
    assert call(world, "admin-a", "GET", "/api/overview", **h).status_code == 200
    for m, p in (WRITE, CONFIG_WRITE):
        r = call(world, "admin-a", m, p, **h)
        assert r.status_code == 403 and r.json() == {"error": "preview_read_only"}, (m, p)
    # without the header the admin still writes
    assert call(world, "admin-a", *WRITE).status_code == 200


def test_a_preview_answers_as_the_role_would_with_real_refusals(world):
    world.flag = True
    world.roles[RID] = {"id": RID, "name": "Finance reviewer", "capabilities": FINANCE["capabilities"], "legacy_actions": [],
                        "profile": FINANCE["profile"]}
    h = {"X-CC-Preview-Role": RID + ";ws_1"}
    r = call(world, "admin-a", "GET", "/api/runs", **h)
    assert r.status_code == 403 and r.json() == {"error": "aggregate_only"}
    assert call(world, "admin-a", "GET", "/api/overview", **h).status_code == 200
    r = call(world, "admin-a", *DEBUG, **h)
    assert r.status_code == 403 and r.json()["capability"] == "debug.inspect"
    v = view(world, "admin-a", **h)
    assert v["landing"] == "cost" and v["pages"] == ["overview", "cost", "control-tower"]
    assert v["preview"] == {"role": RID, "name": "Finance reviewer", "honoured": True, "node": "ws_1"}


def test_a_preview_role_that_does_not_exist_or_is_malformed(world):
    world.flag = True
    r = call(world, "admin-a", "GET", "/api/overview", **{"X-CC-Preview-Role": "crole_ffffffffffffffff"})
    assert r.status_code == 404 and r.json() == {"error": "preview_role_not_found"}
    r = call(world, "admin-a", "GET", "/api/overview", **{"X-CC-Preview-Role": "not a role!"})
    assert r.status_code == 400 and r.json() == {"error": "invalid_preview_role"}
    r = call(world, "admin-a", "GET", "/api/overview", **{"X-CC-Preview-Role": "nope_preset"})
    assert r.status_code == 404


def test_the_header_of_a_non_holder_is_ignored_and_audited(world):
    world.flag = True
    h = {"X-CC-Preview-Role": "admin"}
    r = call(world, "viewer-v", "GET", "/api/overview", **h)
    assert r.status_code == 200, "the request proceeds as the real principal"
    assert call(world, "viewer-v", "GET", "/api/overview", **h).status_code == 200
    denied = [a for a in world.audit if a[0] == "role_denied"]
    assert len(denied) == 1 and denied[0][1] == "admin" and denied[0][2] == "viewer-v" and "roles_manage_required" in denied[0][3]
    v = view(world, "viewer-v", **h)
    assert v["preview"]["honoured"] is False and v["restricted"] is False
    assert view(world, "viewer-v")["pages"] == v["pages"], "never the previewed role's pages"
    # a write by a non-holder is not refused as a preview: the header is simply ignored
    assert call(world, "operator-o", *WRITE, **h).status_code == 200


def test_role_preview_is_audited_once_per_start(world):
    world.flag = True
    h = {"X-CC-Preview-Role": "viewer"}
    for _ in range(3):
        call(world, "admin-a", "GET", "/api/overview", **h)
    view(world, "admin-a", **h)
    started = [a for a in world.audit if a[0] == "role_preview"]
    assert len(started) == 1 and started[0][1] == "viewer" and started[0][2] == "admin-a"
    # another role is another start
    call(world, "admin-a", "GET", "/api/overview", **{"X-CC-Preview-Role": "operator"})
    assert len([a for a in world.audit if a[0] == "role_preview"]) == 2


def test_a_narrowed_holder_of_roles_manage_previews_intersected_with_what_they_hold(world):
    world.flag = True
    give(world, "operator-mgr", {**FINANCE, "capabilities": ["overview.view", "roles.manage"], "profile": {}})
    pv = view(world, "operator-mgr", **{"X-CC-Preview-Role": "viewer"})
    assert pv["preview"]["honoured"] is True
    assert pv["capabilities"] == ["overview.view"], "viewer INTERSECT what the previewer holds: never more"
    assert pv["pages"] == ["overview", "control-tower"]


# --- X-CC-Epoch -------------------------------------------------------------------------------------------------------------

def test_the_epoch_header_follows_the_auth_epoch(world):
    world.flag = True
    r = call(world, "viewer-v", "GET", "/api/overview")
    assert r.headers["x-cc-epoch"] == "7"
    # no credential: no header
    assert "x-cc-epoch" not in world.client.get("/api/overview").headers


# --- widget metric capability (T2.4) ------------------------------------------------------------------------------------------

def test_a_widget_metric_needs_its_capability(world):
    world.flag = True
    narrowed = {"restricted": True, "capabilities": ["cost.view_totals"], "actions": ["read"], "preview": None}
    ok = widgets_api.check_metric_capability(narrowed, {"metric": "spend"})
    assert ok is None
    with pytest.raises(widgets_api.Refused) as e:
        widgets_api.check_metric_capability(narrowed, {"metric": "blocked"})
    assert e.value.status == 403 and e.value.payload == {"error": "capability_required", "capability": "guard.view"}
    with pytest.raises(widgets_api.Refused) as e:
        widgets_api.check_metric_capability(narrowed, {"source": "runs"})
    assert e.value.payload["capability"] == "runs.view_rows"
    # no view, or one that is not narrowed: nothing is checked
    assert widgets_api.check_metric_capability(None, {"metric": "blocked"}) is None
    assert widgets_api.check_metric_capability({**narrowed, "restricted": False}, {"metric": "blocked"}) is None


def test_the_query_refuses_before_running_anything(world):
    body = {"spec": {"id": "a", "kind": "stat", "metric": "blocked"}, "page": "overview"}
    narrowed = {"restricted": True, "capabilities": ["cost.view_totals"], "actions": ["read"], "preview": None}
    status, payload = widgets_api.query(None, body, None, view=narrowed)
    assert status == 403 and payload == {"error": "capability_required", "capability": "guard.view"}


def test_every_widget_metric_names_a_capability():
    from context_compiler import metric_defs
    schema = role_view._call({"op": "role_schema"})
    mapped = {m["metric"]: m["capability"] for m in schema["metrics"]}
    caps = {c["id"] for c in schema["capabilities"]}
    keys = set(metric_defs._all())
    assert keys and keys <= set(mapped), sorted(keys - set(mapped))
    assert set(mapped.values()) <= caps and "@runs" in mapped


# --- the route table ---------------------------------------------------------------------------------------------------------

def test_me_view_is_declared_read_and_global_and_404_locally():
    assert access.ROUTE_PERMISSIONS[("GET", "/api/me/view")] == "read"
    assert scope.ROUTE_SCOPES[("GET", "/api/me/view")] == scope.GLOBAL
    app = FastAPI()
    role_view_api.register_routes(app, lambda: None)
    assert any(getattr(r, "path", "") == "/api/me/view" for r in app.router.routes)
