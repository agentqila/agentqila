"""Scope classes without a database: every route is classified (unlisted means org-wide), local mode changes nothing,
and shared mode without a database denies every scoped read."""
from __future__ import annotations

import contextlib

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.routing import APIRoute  # noqa: E402

from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import CATALOG, GLOBAL, ORG, ROUTE_SCOPES, RUN, RUNS_LIST, STREAM, scope_class  # noqa: E402
from _dash import AlertJobsStub, auth, make_user, remote_client  # noqa: E402


class _Pool:
    @contextlib.contextmanager
    def connection(self):
        yield None


class FakeDB(AlertJobsStub):
    read_only = False
    _pool = _Pool()
    calls: list = []

    def query_runs(self, since, limit, sort, client, origin=""):  # no `namespaces`: local mode never passes it
        FakeDB.calls.append((limit, sort))
        return []

    def guard_counts(self, ids):
        return {}


def _app(monkeypatch, db=None, mode=None, bind="127.0.0.1"):
    if mode is None:
        monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    else:
        monkeypatch.setenv("CC_INSTALL_MODE", mode)
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return server.create_app("", bind_host=bind)


def test_every_scope_entry_is_a_declared_route_and_every_run_route_is_run_scoped():
    assert set(ROUTE_SCOPES) <= set(ROUTE_PERMISSIONS), "scope entries for routes that do not exist"
    run_routes = {k for k in ROUTE_PERMISSIONS if k[0] == "GET" and k[1].startswith("/api/runs/{run_id}")}
    assert run_routes and all(ROUTE_SCOPES.get(k) == RUN for k in run_routes)
    assert ROUTE_SCOPES[("GET", "/api/runs")] == RUNS_LIST
    assert scope_class(("GET", "/api/stats")) == ORG and scope_class(("GET", "/api/zz-new")) == ORG
    assert scope_class(None) == ORG
    # the live stream filters per event (SSEManager), so it is neither org-wide nor global: its own class
    assert ROUTE_SCOPES[("GET", "/api/events")] == STREAM and scope_class(("GET", "/api/events")) == STREAM


#: Routes that may rely on the implicit `org` default. Empty on purpose: a new route names its scope class in
#: scope.ROUTE_SCOPES (ORG is a valid, explicit answer); add a route here only with a reason in the commit.
INTENDED_ORG_DEFAULTS: frozenset = frozenset()


def test_every_route_declares_a_scope(monkeypatch):
    from starlette.routing import WebSocketRoute
    app = _app(monkeypatch, FakeDB())
    served = {(m, r.path) for r in app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    served |= {("WS", r.path) for r in app.routes if isinstance(r, WebSocketRoute)}
    unlisted = {k for k in served if k not in ROUTE_SCOPES} - INTENDED_ORG_DEFAULTS
    assert not unlisted, f"routes with no explicit scope class (add them to scope.ROUTE_SCOPES): {sorted(unlisted)}"
    assert INTENDED_ORG_DEFAULTS <= served, "stale allow-list entries"
    # a route not listed anywhere is still org-wide (deny by default), never open
    assert scope_class(("GET", "/api/zz-new")) == ORG
    assert {k for k, v in ROUTE_SCOPES.items() if v == GLOBAL} <= served | {("GET", "/"), ("GET", "/{path:path}")}
    # the 129 routes that used to rely on the default keep the class they had
    assert ROUTE_SCOPES[("GET", "/api/guard/settings")] == ORG and ROUTE_SCOPES[("DELETE", "/api/spans/{span_id}")] == ORG


def test_local_mode_is_the_default_on_loopback_and_filters_nothing(monkeypatch):
    FakeDB.calls = []
    app = _app(monkeypatch, FakeDB())
    assert app.state.install_mode == "local"
    viewer = make_user(app, Role.VIEWER)
    c = remote_client(app)
    ctx = c.get("/api/catalog/context", headers=auth(viewer.token)).json()
    assert ctx["mode"] == "local" and ctx["org_wide"] is True
    r = c.get("/api/runs", headers={**auth(viewer.token), "X-CC-Scope": "ns_whatever"})
    assert r.status_code == 200 and FakeDB.calls == [(100, "recent")]


def test_shared_mode_without_a_database_denies_scoped_reads_but_not_global_routes(monkeypatch):
    app = _app(monkeypatch, None, mode="shared")
    assert app.state.install_mode == "shared"
    for role in (Role.ADMIN, Role.VIEWER):
        u = make_user(app, role)
        c = remote_client(app)
        assert c.get("/api/runs", headers=auth(u.token)).json()["error"] == "scope_unavailable"
        assert c.get("/api/stats", headers=auth(u.token)).status_code == 503
        assert c.get("/api/version", headers=auth(u.token)).status_code == 200


def test_catalog_routes_have_their_classes_and_admin_catalog_routes_stay_org_wide():
    # Task 6 routes: the context is global, the per-node reads decide per node (catalog_api.py), and every
    # /api/admin/catalog route is org-wide administration: listed ORG (admin-only in shared mode) ahead of the
    # handler's own Rust manage check on the target.
    catalog_routes = {k for k in ROUTE_PERMISSIONS if "/catalog/" in k[1]}
    # 19: + PATCH /api/admin/catalog/assets/{asset_id}/governance (capgov E1, org-wide admin route)
    # 20: + PUT /api/admin/catalog/tool-bindings (capgov G2, org-wide admin route)
    # 21: + DELETE /api/admin/catalog/nodes/{node_id} (namespace console: delete an empty node)
    assert len(catalog_routes) == 34  # 34: + the Context catalog page's levels, rollup, policy-locks reads and its five admin writes (catalog_view_api); 26: + /api/catalog/health; 22: + GET /api/catalog/nodes/{node_id}/people; 23: + .../history; 25: + /api/catalog/registry and .../effective-policy
    assert ROUTE_SCOPES[("GET", "/api/catalog/context")] == GLOBAL
    reads = {("GET", "/api/catalog/tree"), ("GET", "/api/catalog/nodes/{node_id}"),
             ("GET", "/api/catalog/effective/{node_id}"), ("GET", "/api/catalog/assets/{asset_id}"),
             ("GET", "/api/catalog/search"), ("GET", "/api/catalog/nodes/{node_id}/grants"),
             ("GET", "/api/catalog/nodes/{node_id}/home"),  # slice 3; level home
             ("GET", "/api/catalog/nodes/{node_id}/people"),
             ("GET", "/api/catalog/nodes/{node_id}/history")}
    assert all(ROUTE_SCOPES[k] == CATALOG for k in reads)
    admin = {k for k in catalog_routes if k[1].startswith("/api/admin/catalog/")}
    # 18: + the Context catalog page's policy locks and registry writes (catalog_view_api)
    assert len(admin) == 18 and all(ROUTE_SCOPES.get(k) == ORG for k in admin)


def test_shared_mode_without_a_database_refuses_org_wide_websockets(monkeypatch):
    # BaseHTTPMiddleware passes WebSockets straight through: the guard must still check them (deny when unreadable).
    from starlette.websockets import WebSocketDisconnect
    app = _app(monkeypatch, None, mode="shared")
    u = make_user(app, Role.ADMIN)
    c = remote_client(app)
    url = str(c.base_url).replace("http", "ws", 1).rstrip("/") + "/api/breakpoints/ws"
    with c.websocket_connect(url, headers={"origin": "http://dash.example:8741", **auth(u.token)}) as ws:
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_text()
    assert e.value.code == 4403


def test_a_reformatted_run_list_sql_fails_closed_instead_of_dropping_the_scope_filter(monkeypatch):
    monkeypatch.setattr(server, "RUN_LIST_SQL", "SELECT 1 FROM cc_runs r ORDER BY {order}")  # no "\nORDER BY "
    db = server._DashboardDB.__new__(server._DashboardDB)
    db._pool = _Pool()
    with pytest.raises(RuntimeError):
        db.query_runs("2026-01-01", 10, "recent", "", "", namespaces=["ns_a"])


def test_shared_mode_with_no_resolved_scope_lists_nothing_not_everything(monkeypatch):
    class Spy(FakeDB):
        seen: list = []

        def query_runs(self, since, limit, sort, client, origin="", namespaces=None, workspace="ws_default"):
            Spy.seen.append(namespaces)
            return []

    from context_compiler.dashboard import scope as scope_mod
    app = _app(monkeypatch, Spy(), mode="shared")
    admin = make_user(app, Role.ADMIN)
    monkeypatch.setattr(scope_mod, "workspace_filter", lambda: None)
    monkeypatch.setattr(scope_mod.ScopeGuard, "_resolve", lambda *a, **k: {"mode": "shared", "all": False, "namespaces": []})
    r = remote_client(app).get("/api/runs", headers=auth(admin.token))
    assert r.status_code == 200 and Spy.seen == [[]]


def test_runs_list_text_search_is_one_escaped_parameter_before_the_scope_filter():
    seen = {}

    class Pool:
        @contextlib.contextmanager
        def connection(self):
            yield None

    db = server._DashboardDB.__new__(server._DashboardDB)
    db._pool = Pool()

    def fake(conn, sql, params):
        seen["sql"], seen["params"] = sql, params
        raise RuntimeError("stop")

    db._runs_query = fake
    with pytest.raises(RuntimeError):
        db.query_runs("2026-01-01", 10, "recent", "", "", namespaces=["ns_a"], q="50%_x'; DROP")
    assert seen["params"]["q_like"] == "%50" + chr(92) + "%" + chr(92) + "_x'; DROP%"
    assert "DROP" not in seen["sql"] and "ILIKE %(q_like)s" in seen["sql"]
    assert seen["sql"].index("q_like") < seen["sql"].index("scope_namespaces") < seen["sql"].index("ORDER BY")
    with pytest.raises(RuntimeError):  # no q: the SQL has no search clause
        db.query_runs("2026-01-01", 10, "recent", "", "")
    assert "q_like" not in seen["sql"] and "q_like" not in seen["params"]


def test_runs_list_passes_q_only_when_given_and_caps_its_length(monkeypatch):
    class Spy(FakeDB):
        seen: list = []

        def query_runs(self, since, limit, sort, client, origin="", q=None):
            Spy.seen.append(q)
            return []

    app = _app(monkeypatch, Spy())
    h = auth(make_user(app, Role.VIEWER).token)
    c = remote_client(app)
    assert c.get("/api/runs?q=%20abc%20", headers=h).status_code == 200
    assert c.get("/api/runs", headers=h).status_code == 200
    assert Spy.seen == ["abc", None]  # without q the call is exactly as before
    assert c.get("/api/runs?q=" + "x" * 65, headers=h).status_code == 422


#: Mutating routes whose table permission is only `read`: the permission is a ceiling for every role, and the scope
#: class (or the handler, per node) is the real check. Decision (fix-dash 11): they are NOT raised to `config`, because
#: workspace admins and holders of a manage grant on one asset are ordinary viewer/operator accounts by design; raising
#: the table would lock them out. This test fixes the list, so a new mutating `read` route needs a reviewed entry.
_READ_MUTATIONS_GUARDED_BY_SCOPE = {
    "ws_manage": {("PUT", "/api/w/{workspace_id}/members/{principal_id}"),
                  ("POST", "/api/account/workspaces/{workspace_id}/transfer-ownership"),  # access plan B (workspace admin or org admin)
                  ("DELETE", "/api/w/{workspace_id}/members/{principal_id}"),
                  ("PUT", "/api/w/{workspace_id}/context-budgets"), ("PUT", "/api/w/{workspace_id}/responses-policy"),
                  ("POST", "/api/w/{workspace_id}/projects"),
                  ("PUT", "/api/w/{workspace_id}/projects/{project_id}/members/{principal_id}"),
                  ("DELETE", "/api/w/{workspace_id}/projects/{project_id}/members/{principal_id}"),
                  ("PUT", "/api/w/{workspace_id}/projects/{project_id}/catalogs/{catalog_id}"),
                  ("DELETE", "/api/w/{workspace_id}/projects/{project_id}/catalogs/{catalog_id}"),
                  # application onboarding (workspace admin only; E1b adds the delegated owner path through the Rust decision)
                  ("POST", "/api/w/{workspace_id}/applications"), ("PATCH", "/api/w/{workspace_id}/applications/{application_id}"),
                  ("POST", "/api/w/{workspace_id}/applications/{application_id}/credentials"),
                  ("POST", "/api/w/{workspace_id}/applications/{application_id}/proxy-token"),
                  ("POST", "/api/w/{workspace_id}/applications/{application_id}/federation"),
                  ("PUT", "/api/w/{workspace_id}/agent-proposals/settings"),
                  ("POST", "/api/w/{workspace_id}/agent-proposals/{application_id}/{agent}/approve"),
                  ("POST", "/api/w/{workspace_id}/agent-proposals/{application_id}/{agent}/dismiss"),
                  ("POST", "/api/w/{workspace_id}/application-proposals/{name}/approve"),
                  ("POST", "/api/w/{workspace_id}/application-proposals/{name}/dismiss"),
                  ("POST", "/api/w/{workspace_id}/applications/{application_id}/agents/{agent_id}/register"),
                  ("PUT", "/api/w/{workspace_id}/agent-registry/{name}"),
                  ("PUT", "/api/w/{workspace_id}/agent-registry/{name}/applications/{application_id}"),
                  ("DELETE", "/api/w/{workspace_id}/agent-registry/{name}/applications/{application_id}"),
                  ("PUT", "/api/w/{workspace_id}/application-defaults"),
                  ("PUT", "/api/w/{workspace_id}/attribution/profiles/{client_profile}"),
                  ("DELETE", "/api/w/{workspace_id}/attribution/profiles/{client_profile}"),
                  ("PUT", "/api/w/{workspace_id}/applications/{application_id}/use-list"),
                  ("PUT", "/api/w/{workspace_id}/applications/{application_id}/agents/{agent_id}/use-list")},
    "catalog": {("POST", f"/api/account/{kind}/{{{ident}}}/{act}") for kind, ident in
                (("mcp-servers", "server_id"), ("a2a-agents", "agent_id")) for act in ("approve", "probe")}
               # policy exception request (catalog_view_api): permission `read`; the handler lets only a caller who can read the
               # asset (Rust's read decision on its schema) ask, and the request stays pending until an admin decides it
               | {("POST", "/api/policy/exceptions")}
               # stored alerts (alert_jobs): acknowledge/resolve decide in the handler (alert_jobs.act: monitoring scope
               # plus role and department-admin delegation), like the other /api/monitor roll-ups
               | {("POST", "/api/monitor/alert-states/{key}/acknowledge"), ("POST", "/api/monitor/alert-states/{key}/resolve")}
               # prompt management (prompt_api.py, Confident parity): permission `read`; the handler decides per prompt asset in
               # the request's workspace through the Rust catalog decision
               | {("POST", "/api/prompts"), ("POST", "/api/prompts/{name}/versions"), ("PUT", "/api/prompts/{name}/labels/{label}"),
                  ("POST", "/api/prompts/{name}/rollback"), ("POST", "/api/prompts/{name}/archive")},
    # a person's own tighten-only telemetry rules: writes only users[<the signed-in principal>] of the workspace profile,
    # validated by Rust (never looser than the workspace); membership of the workspace is checked by the handler
    "workspace": {("PUT", "/api/telemetry/schema/me"),
                  # the regression gate (eval E6): a verdict computed in Rust from this workspace's stored scores, nothing written
                  ("POST", "/api/eval/gate"),
                  # summarise an uploaded DeepEval run: computes counts and means in Rust, nothing stored (eval_review_api.py)
                  ("POST", "/api/eval/import-run"),
                  # widget dashboards: a POST that carries a widget spec and only reads (widgets_api.py); the run set is the Overview's
                  ("POST", "/api/widgets/query"), ("POST", "/api/widgets/query.csv"),
                  # reviewed 2026-11-28: computations over the request body in Rust, nothing stored
                  ("POST", "/api/models/bindings/check"), ("POST", "/api/models/cost-estimate"),
                  ("POST", "/api/models/slm-worth-it"), ("POST", "/api/judge-rules/preview"),
                  # reviewed 2026-11-30: Preview before acting: Rust simulation over this workspace's recorded requests,
                  # stores only the preview record (cc_action_previews) next to the action
                  ("POST", "/api/actions/{key}/preview")},
    # pure computations over the request body, nothing stored
    # the SPA reports a page open: counts of route patterns, no team data (access "read", scope GLOBAL)
    "global": {("POST", "/api/usage/page"),
               # reviewed 2026-11-28: each writes only the signed-in person's own record, or decides in the handler
               # through the Rust core: profile (own name, own password, own other sessions), own scope preferences,
               # onboarding (Rust step rule with the admin flag), view-as (Rust substitution, only reachable roles),
               # automatic identity mappings (org admin, or a department admin inside their own department)
               ("PATCH", "/api/profile"), ("POST", "/api/profile/password"), ("POST", "/api/profile/sessions/end-others"),
               ("POST", "/api/profile/api-keys"), ("DELETE", "/api/profile/api-keys/{key_id}"),
               ("PUT", "/api/account/scope-prefs"), ("POST", "/api/onboarding"),
               ("POST", "/api/me/view-as"), ("DELETE", "/api/me/view-as"),
               ("POST", "/api/account/identity/auto/mappings"), ("DELETE", "/api/account/identity/auto/mappings/{mapping_id}"),
               # delegated administration (D-E1): permission `read`, the handler's Rust decision (delegated_decide) is the gate
               # access review campaigns (access plan E): permission `read`, the Rust owner-scope decision (access_reviews) is the gate
               ("POST", "/api/account/access-reviews"), ("PUT", "/api/account/access-reviews/{review_id}/items/{item_id}"),
               ("POST", "/api/account/access-reviews/{review_id}/close"), ("POST", "/api/account/access-reviews/{review_id}/apply"),
               # compliance frameworks (2026-11-23): permission `read`; org admin, or the scope's own admin by the Rust scope rule, is the gate
               ("POST", "/api/compliance/frameworks"), ("POST", "/api/compliance/scan"), ("POST", "/api/compliance/attest"),
               ("POST", "/api/posture/agentic/attest"),
               ("POST", "/api/account/delegations"), ("DELETE", "/api/account/delegations/{delegation_id}"),
               ("POST", "/api/account/departments/{department_id}/delegations"),
               ("DELETE", "/api/account/departments/{department_id}/delegations/{delegation_id}")},
    "org": {("POST", "/api/analytics/chart"), ("POST", "/api/context-analytics/simulate"),
            ("POST", "/api/rules/describe"), ("POST", "/api/rules/preview"), ("POST", "/api/rules/repeat-view"),
            ("POST", "/api/rules/validate")},
    # clients editor: the Rust validator and matcher over the body, nothing stored (clients_api.py); install-wide file
    "install": {("POST", "/api/connect/clients/validate"), ("POST", "/api/connect/clients/match")},
}


def test_mutating_routes_with_only_read_are_the_reviewed_ones():
    from context_compiler.dashboard.access import WRITE_METHODS
    found = {k for k, v in ROUTE_PERMISSIONS.items() if k[0] in WRITE_METHODS and v == "read"}
    reviewed = set().union(*_READ_MUTATIONS_GUARDED_BY_SCOPE.values())
    assert found == reviewed, f"unreviewed: {sorted(found - reviewed)}; stale: {sorted(reviewed - found)}"
    for cls, keys in _READ_MUTATIONS_GUARDED_BY_SCOPE.items():
        assert all(ROUTE_SCOPES[k] == cls for k in keys), cls


def test_a_read_only_principal_who_is_not_a_workspace_admin_cannot_change_members_or_policy(monkeypatch):
    # local mode: ws_manage needs the admin role (403 ws_admin_required), whatever the table says
    app = _app(monkeypatch, FakeDB())
    viewer = make_user(app, Role.VIEWER)
    c = remote_client(app)
    for method, path in (("PUT", "/api/w/ws_default/members/p1"), ("DELETE", "/api/w/ws_default/members/p1"),
                         ("PUT", "/api/w/ws_default/context-budgets"), ("PUT", "/api/w/ws_default/responses-policy"),
                         ("POST", "/api/w/ws_default/projects")):
        r = c.request(method, path, headers=auth(viewer.token), json={})
        assert r.status_code == 403, (method, path, r.status_code, r.text)


#: Routes that act on what the installation has once (provider keys, instance settings, debug mode): with more than one
#: organization in shared mode only an install administrator reaches them (test_install_admin_scope_pg.py).
INSTALL_WIDE = {("GET", "/api/connect/provider-keys"), ("PUT", "/api/connect/provider-keys/{family}"),
                ("DELETE", "/api/connect/provider-keys/{family}"), ("POST", "/api/connect/provider-keys/check"),
                ("GET", "/api/settings/instance"), ("GET", "/api/settings/story"), ("GET", "/api/settings/presets"), ("GET", "/api/switchboard"), ("GET", "/api/setup/mode"), ("PUT", "/api/setup/mode"), ("GET", "/api/setup/preset"), ("POST", "/api/setup/preset"),
                ("GET", "/api/setup/adopters"), ("GET", "/api/setup/export"),
                ("PUT", "/api/settings/instance/{name}"), ("DELETE", "/api/settings/instance/{name}"),
                ("PUT", "/api/debug/setup/switch"),
                ("GET", "/api/auth/mfa-policy"), ("PUT", "/api/auth/mfa-policy"),  # the install-wide MFA requirement
                # client profiles and upstreams (upstream hosts, credential references)
                ("GET", "/api/connect/clients/config"), ("POST", "/api/connect/clients/validate"),
                ("POST", "/api/connect/clients/match"), ("PUT", "/api/connect/clients/config"),
                ("GET", "/api/connect/clients/versions"), ("POST", "/api/connect/clients/revert"),
                ("GET", "/api/connect/upstreams/config"), ("POST", "/api/connect/upstreams/validate"),
                ("PUT", "/api/connect/upstreams/config"), ("GET", "/api/connect/upstreams/versions"),
                ("POST", "/api/connect/upstreams/revert"), ("POST", "/api/connect/upstreams/test"),
                ("GET", "/api/connect/routing"),
                # page-use recording, feature and kill switches, extensions
                ("PUT", "/api/usage/settings"), ("GET", "/api/usage/pages"),
                ("GET", "/api/features/control"), ("POST", "/api/features/kill"), ("POST", "/api/features/override"), ("POST", "/api/features/overrides/clear"),
                ("GET", "/api/features/requests"), ("POST", "/api/features/requests/{request_id}/approve"),
                ("POST", "/api/features/requests/{request_id}/reject"), ("POST", "/api/features/requests/{request_id}/cancel"),
                ("GET", "/api/extensions"), ("GET", "/api/extensions/provides"), ("POST", "/api/extensions/validate"),
                ("POST", "/api/extensions/install"), ("POST", "/api/extensions/{extension_id}/review"),
                ("POST", "/api/extensions/{extension_id}/enable"), ("POST", "/api/extensions/{extension_id}/disable"),
                ("POST", "/api/extensions/{extension_id}/remove"), ("POST", "/api/extensions/{extension_id}/kill"),
                ("POST", "/api/extensions/{extension_id}/unkill"), ("POST", "/api/extensions/requests/{state_id}/approve"),
                ("POST", "/api/extensions/requests/{state_id}/reject"), ("GET", "/api/community/catalog")}


def test_mfa_policy_is_install_wide_and_self_service_mfa_is_not():
    from context_compiler.dashboard.scope import INSTALL
    assert ROUTE_SCOPES[("PUT", "/api/auth/mfa-policy")] == INSTALL == ROUTE_SCOPES[("GET", "/api/auth/mfa-policy")]
    assert ROUTE_SCOPES[("POST", "/api/auth/mfa/enrol")] == GLOBAL == ROUTE_SCOPES[("POST", "/api/auth/mfa/confirm")]


def test_no_delegated_access_route_is_an_install_route():
    """Delegated administration admits on its own table; an install route there would skip the install admin."""
    from context_compiler import delegated_access as da
    from context_compiler.dashboard.scope import INSTALL
    routes = {tuple(k) for k in getattr(da, "ROUTES")}
    assert not {k for k in routes if ROUTE_SCOPES.get(k) == INSTALL}


def test_reserved_and_lookalike_names_are_normalised():
    from context_compiler.dashboard.scope import is_reserved_account_name, names_install_admin
    assert is_reserved_account_name(" API-Key ") and is_reserved_account_name("push-token") and is_reserved_account_name("LOCAL")
    assert not is_reserved_account_name("alice")
    assert names_install_admin("Admin") and names_install_admin("ａdmin")  # fullwidth a: NFKC folds it


def test_install_wide_routes_are_the_install_class():
    from context_compiler.dashboard.scope import INSTALL
    assert {k for k, v in ROUTE_SCOPES.items() if v == INSTALL} == INSTALL_WIDE


def test_install_admins_default_to_the_bootstrap_admin_and_follow_cc_install_admins(monkeypatch):
    from context_compiler.dashboard.scope import is_install_admin
    monkeypatch.delenv("CC_INSTALL_ADMINS", raising=False)
    assert is_install_admin({"sub": "admin", "role": Role.ADMIN})
    assert not is_install_admin({"sub": "alice", "role": Role.ADMIN})
    assert not is_install_admin({"sub": "admin", "role": Role.OPERATOR})  # the admin role is still required
    monkeypatch.setenv("CC_INSTALL_ADMINS", " alice, bob ")
    assert is_install_admin({"sub": "alice", "role": Role.ADMIN}) and is_install_admin({"sub": "bob", "role": Role.ADMIN})
    assert not is_install_admin({"sub": "admin", "role": Role.ADMIN})  # the list replaces the default


def test_local_mode_keeps_install_wide_routes_for_any_admin(monkeypatch):
    from context_compiler import provider_keys_api
    monkeypatch.setattr(provider_keys_api, "fetch_proxy_status", lambda: None)  # never the running proxy
    app = _app(monkeypatch, FakeDB())
    admin = make_user(app, Role.ADMIN)
    c = remote_client(app)
    for method, path in (("GET", "/api/settings/instance"), ("GET", "/api/settings/story")):
        r = c.request(method, path, headers=auth(admin.token))
        assert r.status_code == 200, (method, path, r.status_code, r.text[:200])
