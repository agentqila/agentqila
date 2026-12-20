"""Aggregate-only gate (telemetry stage 2, S3): in a workspace whose stored mode is `aggregate_only` the per-person,
per-session and per-run GET routes answer 403 {"error": "aggregate_only"} for a caller who is not the custodian, and the
cost response leaves out `principals`. The gate lives in scope.ScopeGuard; other modes, other workspaces, /api/audit
and the schema/privacy-mode routes are untouched. Shared-mode scratch database of test_workspace_scope."""
from __future__ import annotations

import json
import re

import pytest

from _scratch_pg import requires_postgres
from test_workspace_scope import ws_world  # noqa: F401
from _dash import auth, remote_client

from context_compiler import privacy_stage as ps
from context_compiler import telemetry_rules as tr
from context_compiler.dashboard import scope as scope_mod


def _prof(mode):
    return {"version": 1, "catalog_version": str(tr.options()["catalog_version"]), "mode": mode, "min_group_size": 5}


def _set(w, ws, raw):
    import psycopg
    with psycopg.connect(w.dsn) as c:
        c.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) VALUES (%s, "
                  "jsonb_build_object('telemetry_schema', %s::jsonb)) ON CONFLICT (workspace_id) DO UPDATE SET "
                  "settings = EXCLUDED.settings", (ws, json.dumps(raw)))
        c.commit()
    ps._reset_for_tests()


def _get(w, path, ws):
    return remote_client(w.app).get(path, headers={**auth(w.users["admin"].token), "X-CC-Workspace": ws})


def _paths(w):
    rid = w.fin[0]
    return ["/api/users", "/api/sessions", "/api/scope/sessions", "/api/handoffs/sessions",
            "/api/handoffs/session/p/s1", f"/api/w/{w.ws_fin}/members", f"/api/w/{w.ws_fin}/tokens/all",
            "/api/account/principals", "/api/runs", "/api/runs/heatmap", "/api/runs/stale", "/api/runs/running",
            "/api/runs/ops", "/api/runs/by-span/x", f"/api/runs/{rid}"] + [
        f"/api/runs/{rid}/{s}" for s in ("execution", "requests", "context", "quality", "timeline", "flight-recorder",
                                          "tool-calls/x", "warnings", "health", "time-use", "tool-graph", "lineage",
                                          "agents", "delegation", "plan", "eta", "advisor", "guard", "handoffs")] + [
        "/api/trace/request/x", "/api/trace/graph", "/api/trace/fired", "/api/spans", "/api/spans/x/calls",
        "/api/content/x", "/api/scope/runs", "/api/scope/lineage", "/api/scope/tool-decisions",
        "/api/llm-usage/calls", "/api/cache-misses", "/api/context-diff", "/api/delegation/summary", "/api/events",
        "/api/tool-decisions", "/api/lineage", "/api/lineage/x", "/api/analytics/lineage", "/api/guard/events",
        "/api/scope/runs-behind", "/api/breakpoints/events", "/api/agent-analytics", "/api/series", "/api/compression-breakdown",
        "/api/telemetry/timeseries", "/api/guard/series", "/api/analytics/tools", "/api/evaluation", "/api/reliability",
        "/api/time-use/daily",
        f"/api/w/{w.ws_fin}/applications/app-x/agents", f"/api/w/{w.ws_fin}/applications/app-x/runs"]


def _blocked(r):
    return r.status_code == 403 and r.json() == {"error": "aggregate_only"}


@requires_postgres
def test_every_listed_route_is_403_in_aggregate_only_and_served_elsewhere(ws_world):  # noqa: F811
    w = ws_world
    _set(w, w.ws_fin, _prof("aggregate_only"))
    for p in _paths(w):
        assert _blocked(_get(w, p, w.ws_fin)), p
    # a second workspace in the same process, standard (the org-wide lists follow any workspace: tested below)
    for p in [p for p in _paths(w) if p != "/api/events" and p not in ("/api/users", "/api/sessions", "/api/account/principals")]:
        assert not _blocked(_get(w, p.replace(w.ws_fin, w.ws_sup), w.ws_sup)), p
    assert _get(w, "/api/runs", w.ws_sup).status_code == 200


@requires_postgres
@pytest.mark.parametrize("raw", [_prof("pseudonymised_controlled"), _prof("standard"), [1, 2]],
                         ids=["pseudonymised", "standard", "degraded"])
def test_other_modes_and_a_degraded_profile_never_block(ws_world, raw):  # noqa: F811
    w = ws_world
    _set(w, w.ws_fin, raw)
    assert ps.of(None, w.ws_fin) is not None
    for p in [p for p in _paths(w) if p != "/api/events"]:
        assert not _blocked(_get(w, p, w.ws_fin)), p
    assert _get(w, "/api/runs", w.ws_fin).status_code == 200


@requires_postgres
def test_audit_and_the_mode_routes_stay_open_for_an_admin(ws_world):  # noqa: F811
    w = ws_world
    _set(w, w.ws_fin, _prof("aggregate_only"))
    for p in ("/api/audit", "/api/telemetry/schema", "/api/telemetry/schema/options", "/api/privacy-mode"):
        r = _get(w, p, w.ws_fin)
        assert not _blocked(r) and r.status_code == 200, (p, r.status_code, r.text[:200])


@requires_postgres
def test_cost_drops_principals_only_in_aggregate_only(ws_world, monkeypatch):  # noqa: F811
    w = ws_world
    url = f"/api/account/cost/{w.ws_fin}"
    r = _get(w, url, w.ws_fin)
    assert r.status_code == 200 and "principals" in r.json()
    _set(w, w.ws_fin, _prof("aggregate_only"))
    r = _get(w, url, w.ws_fin)
    assert r.status_code == 200 and "principals" not in r.json() and "models" in r.json()
    assert "principals" in _get(w, f"/api/account/cost/{w.ws_sup}", w.ws_sup).json()
    monkeypatch.setattr(scope_mod, "is_custodian", lambda request, workspace: True)
    assert "principals" in _get(w, url, w.ws_fin).json()


@requires_postgres
def test_the_gate_lifts_for_a_custodian(ws_world, monkeypatch):  # noqa: F811
    w = ws_world
    _set(w, w.ws_fin, _prof("aggregate_only"))
    assert _blocked(_get(w, "/api/runs", w.ws_fin))
    monkeypatch.setattr(scope_mod, "is_custodian", lambda request, workspace: True)
    assert _get(w, "/api/runs", w.ws_fin).status_code == 200


def test_the_gate_list_covers_the_app_routes_that_look_like_person_or_session_routes():
    """Every GET route matching the person/session patterns is covered or named in KNOWN_UNCOVERED (a human decided);
    a new or renamed route fails here. Every entry of the gate list also matches a real route."""
    from context_compiler.dashboard import server
    app = server.create_app(None)
    got = {r.path for r in app.router.routes if "GET" in (getattr(r, "methods", None) or ())}
    gate = scope_mod.aggregate_only_routes()
    for pat in gate:
        assert any(scope_mod.is_aggregate_only_route(("GET", p)) and (p == pat or (pat.endswith("*") and p.startswith(pat[:-1])))
                   for p in got), f"gate entry matches no route: {pat}"
    looks = re.compile(r"session|/users|/members|principal|/runs|/trace|/spans|/content/|/audit|/tokens|"
                       r"/delegation|/handoffs|/events|lineage|tool-decisions|agent|analytics")
    from context_compiler import population_gate
    for pat in population_gate.routes():
        assert pat in got, f"population gate entry matches no route: {pat}"
    # S9: a route is covered by the aggregate-only gate OR by the population gate (aggregate answers of a workspace
    # below the minimum group size).
    uncovered = {p for p in got if looks.search(p) and not scope_mod.is_aggregate_only_route(("GET", p))
                 and population_gate.family(("GET", p)) is None}
    assert uncovered == KNOWN_UNCOVERED, sorted(uncovered ^ KNOWN_UNCOVERED)


#: Person/session/run-looking GET routes the gate does not cover, each ruled on (reason beside it). Anything new that
#: matches the pattern must be added to the gate or here by a human.
KNOWN_UNCOVERED = {
    # Added by the tracks merged 2026-11-20; each ruled on here. The first four are administrator views of accounts (the
    # users permission, ORG / ACCOUNT scope), not a workspace's people.
    "/api/account/users/{user_id}/access", "/api/admin/users", "/api/admin/users/{username}/access",
    "/api/admin/users/{username}/history",
    "/api/admin/users/{username}/profile",  # an administrator's read-only view of one account (users permission), like the four above
    "/api/account/identity/auto/runs",  # identity auto-provisioning run records (config permission): administrator accountability, no person sessions
    "/api/posture/agentic",  # agentic security posture: criteria status and evidence rolled up per scope, no person data (ruled 2026-12-03)
    "/api/eval/agentic-summary", "/api/eval/probes/runs", "/api/eval/probes/runs/{run_id}",  # eval probe runs: synthetic probe traffic, not a person's sessions
    "/api/w/{workspace_id}/agent-registry", "/api/w/{workspace_id}/agent-registry/{name}",  # agent definitions: names and bindings, no person data
    "/api/account/connectors/{connector_id}/runs",  # connector sync runs, not person sessions
    "/api/account/identity/service-principals",  # credential admin
    "/api/account/tokens",  # credential admin
    "/api/audit",  # administrator accountability, decision 5
    "/api/audit/config-history",  # E1b auditor view of the same cc_audit_log rows /api/audit serves (decision 5): accountability, ids/actions/actors only
    "/api/audit/would-deny",  # E1b auditor view: per application/tool/reason counts, no person
    "/api/audit/verify",  # hash-chain check of the audit log: ids, counts and reason codes, no person
    "/api/audit/evaluation-evidence",  # E1b auditor view: eval run status counts, no person
    "/api/account/delegations",  # D-E1 delegated administrators: accountability, like /api/audit
    "/api/account/departments/{department_id}/delegations",  # D-E1, same
    "/api/account/a2a-agents",  # agent registry (no per-run data)
    "/api/account/a2a-agents/{agent_id}/card",  # agent registry
    "/api/w/{workspace_id}/agent-proposals",  # agent names an application reported but has not registered (names, framework, counts); no person data
    "/api/w/{workspace_id}/agents",  # agent registry
    "/api/w/{workspace_id}/agent-status",  # per agent connection status (stable agent ids, heartbeats); no person (decision: open, like /api/agents)
    "/api/agents",  # per agent_id: a person only if the SDK sets agent_id to one (decision: open)
    "/api/auth/audit",  # administrator accountability
    "/api/auth/users",  # credential admin
    "/api/datasets/{dataset_id}/runs/{run_id}",  # evaluation dataset run, not a person session
    "/api/eval/runs",  # evaluation runs, not person sessions
    "/api/eval/runs/{run_id}",  # evaluation runs, not person sessions
    "/api/quality-ab/runs",  # quality A/B runs, not person sessions
    "/api/quality-ab/runs/{run_id}",  # quality A/B runs, not person sessions
    "/api/tool-decisions/summary",  # aggregate counts
    "/api/w/{workspace_id}/tokens",  # the caller's own tokens
    "/api/workbench/runs/{run_id}/workflow-version",  # workbench workflow link, not a person session
}


ORG_LISTS = ("/api/users", "/api/sessions", "/api/account/principals")


@requires_postgres
def test_org_wide_lists_are_blocked_from_a_standard_workspace_when_another_is_aggregate_only(ws_world, monkeypatch):  # noqa: F811
    w = ws_world
    for p in ORG_LISTS:
        assert not _blocked(_get(w, p, w.ws_sup)), p  # none aggregate-only
    _set(w, w.ws_fin, [1, 2])  # degraded does not trigger it
    for p in ORG_LISTS:
        assert not _blocked(_get(w, p, w.ws_sup)), p
    _set(w, w.ws_fin, _prof("aggregate_only"))
    for p in ORG_LISTS:
        assert _blocked(_get(w, p, w.ws_sup)), p
    assert _get(w, "/api/runs", w.ws_sup).status_code == 200  # run routes stay per workspace
    monkeypatch.setattr(scope_mod, "is_custodian", lambda request, workspace: True)
    for p in ORG_LISTS:
        assert not _blocked(_get(w, p, w.ws_sup)), p


@requires_postgres
def test_session_query_parameter_is_refused_only_in_aggregate_only(ws_world):  # noqa: F811
    w = ws_world
    scopes = ("/api/compression-scope", "/api/compliance-scope", "/api/budget-scope")
    _set(w, w.ws_fin, _prof("aggregate_only"))
    for p in scopes:
        assert _blocked(_get(w, p + "?session=abc", w.ws_fin)), p
        assert not _blocked(_get(w, p + "?session=", w.ws_fin)), p
        assert not _blocked(_get(w, p, w.ws_fin)), p
        assert not _blocked(_get(w, p + "?session=abc", w.ws_sup)), p


#: GET routes that declare a session / run / runs query parameter. The generic rule in ScopeGuard refuses the parameter on
#: all of them (and on any other GET); this pin makes a NEW such route show up here for a human to look at.
PARAM_ROUTES = {
    "/api/alerts/stuck", "/api/budget-scope", "/api/compliance-scope", "/api/compression-breakdown",
    "/api/compression-scope", "/api/context-analytics", "/api/delegation/summary", "/api/eval/production",
    "/api/evaluation", "/api/guard/events", "/api/guard/series", "/api/guard/stops", "/api/llm-usage",
    "/api/llm-usage/calls", "/api/models/summary", "/api/models/{model:path}/series", "/api/moderation",
    "/api/prompt-effectiveness", "/api/prompt-scores", "/api/proxy-ops", "/api/reliability", "/api/rules/analytics",
    "/api/rules/firings", "/api/runs/ops", "/api/runs/running", "/api/runs/stale", "/api/safety",
    "/api/scope/attachments", "/api/scope/lineage", "/api/scope/runs", "/api/scope/runs-behind",
    "/api/scope/pipeline-fired", "/api/scope/pipeline-graph", "/api/scope/summary", "/api/scope/tool-decisions", "/api/series", "/api/spans", "/api/stats",
    "/api/time-use/daily"}
#: Routes that READ these parameters from the raw request instead of declaring them: none today.
UNDECLARED_READERS = set()


def test_every_route_that_takes_a_scope_parameter_is_pinned():
    import inspect
    from context_compiler.dashboard import server
    app = server.create_app(None)
    declared, undeclared = set(), set()
    pat = re.compile(r"query_params.{0,40}['\"](session|runs?)['\"]")
    for r in app.router.routes:
        if "GET" not in (getattr(r, "methods", None) or ()):
            continue
        if {p.name for p in r.dependant.query_params} & set(scope_mod._SCOPE_PARAMS):
            declared.add(r.path)
        else:
            try:
                if pat.search(inspect.getsource(r.endpoint)):
                    undeclared.add(r.path)
            except (OSError, TypeError):
                pass
    assert declared == PARAM_ROUTES, sorted(declared ^ PARAM_ROUTES)
    assert undeclared == UNDECLARED_READERS, sorted(undeclared)


@requires_postgres
def test_a_scope_parameter_is_refused_in_aggregate_only(ws_world, monkeypatch):  # noqa: F811
    w = ws_world
    _set(w, w.ws_fin, _prof("aggregate_only"))
    assert _blocked(_get(w, "/api/stats?session=x", w.ws_fin))
    assert _blocked(_get(w, "/api/series?runs=a,b", w.ws_fin))
    assert _get(w, "/api/stats", w.ws_fin).status_code == 200
    assert not _blocked(_get(w, "/api/stats?session=x", w.ws_sup))
    monkeypatch.setattr(scope_mod, "is_custodian", lambda request, workspace: True)
    assert not _blocked(_get(w, "/api/stats?session=x", w.ws_fin))


@requires_postgres
def test_agent_analytics_is_gated_in_aggregate_only(ws_world):  # noqa: F811
    w = ws_world
    assert not _blocked(_get(w, "/api/agent-analytics", w.ws_fin))
    _set(w, w.ws_fin, _prof("aggregate_only"))
    assert _blocked(_get(w, "/api/agent-analytics", w.ws_fin))


@requires_postgres
def test_org_wide_lists_need_the_custodian_in_every_aggregate_only_workspace(ws_world, monkeypatch):  # noqa: F811
    w = ws_world
    _set(w, w.ws_fin, _prof("aggregate_only"))
    _set_more(w, w.ws_sup, _prof("aggregate_only"))
    monkeypatch.setattr(scope_mod, "is_custodian", lambda request, workspace: workspace == w.ws_fin)
    for p in ORG_LISTS:
        assert _blocked(_get(w, p, w.ws_fin)), p
    monkeypatch.setattr(scope_mod, "is_custodian", lambda request, workspace: True)
    for p in ORG_LISTS:
        assert not _blocked(_get(w, p, w.ws_fin)), p


def _set_more(w, ws, raw):
    """Like _set but keeps the other workspaces' cached profiles."""
    import psycopg
    with psycopg.connect(w.dsn) as c:
        c.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) VALUES (%s, "
                  "jsonb_build_object('telemetry_schema', %s::jsonb)) ON CONFLICT (workspace_id) DO UPDATE SET "
                  "settings = EXCLUDED.settings", (ws, json.dumps(raw)))
        c.commit()
    ps._reset_for_tests()


@requires_postgres
def test_the_breakpoints_websocket_is_closed_1008_in_aggregate_only(ws_world):  # noqa: F811
    from starlette.websockets import WebSocketDisconnect
    w = ws_world
    client = remote_client(w.app)
    url = str(client.base_url).replace("http", "ws", 1).rstrip("/") + "/api/breakpoints/ws"
    hdr = {**auth(w.users["admin"].token), "origin": "http://dash.example:8741"}

    def close_code(ws):
        try:
            with client.websocket_connect(url, headers={**hdr, "X-CC-Workspace": ws}):
                return 0  # accepted: not closed by the gate (leaving the block closes it)
        except WebSocketDisconnect as e:
            return e.code
    _set(w, w.ws_fin, _prof("aggregate_only"))
    assert close_code(w.ws_fin) == 1008
    assert close_code(w.ws_sup) != 1008
