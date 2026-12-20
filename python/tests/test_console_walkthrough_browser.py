"""Walkthrough of every console page and tab (C3 R2 slice 3, plan Task 7, programme 16.18; spec section 11): every
Account console route and tab, every workspace page (each explorer node kind and tab, Tools, Settings) and R1's
/admin/* render their heading and content with 0 page errors, 0 console errors and 0 requests to an unmocked route.
A last test fails when App.jsx gains an /account or /w/:ws route this walkthrough does not visit.

The mocked API answers exactly what the Python API answers: every body is a real answer recorded from the dashboard
app in shared mode on a scratch Postgres database (`_record` below, ids made stable), stored in
fixtures/console_walkthrough_api.json and keyed by method, path, query (without the volatile `since`) and the
X-CC-Workspace header. `test_the_mocked_answers_are_the_python_api_answers` records them again and compares their
shape with the fixture (it needs CC_TEST_POSTGRES_DSN); `CC_RECORD_WALKTHROUGH=1` rewrites the fixture.
A request the fixture does not hold is answered 503 and fails the page's test with its key."""
from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse

import pytest
from _scratch_pg import POSTGRES_DSN, scratch_dsn
from test_shell_browser import BASE, STATIC, _serve

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = pytest.mark.browser

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "console_walkthrough_api.json"
APP_JSX = Path(__file__).resolve().parents[2] / "dashboard" / "src" / "App.jsx"
#: Query parameters whose value is the page's clock (Overview, Runs): left out of the key.
VOLATILE = {"since"}
WS = "ws_fin"
RUN = "00000000-0000-4000-8000-0000000000a1"
CHILD = "00000000-0000-4000-8000-0000000000c1"
TOOL, PROMPT = "asset_00000000000000a1", "asset_00000000000000a2"
GROUP = "grp_00000000000000c1"
TOKEN = "3f9a1c2d4e5b6a70"
REVIEW = "rev_000000000000000000000a31"
DEPT = "dep_2b99350e0db97ad0cbcb55c20ee8bafa"


def _key(method: str, path: str, query: str, ws: str | None) -> str:
    q = urlencode([(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k not in VOLATILE])
    return f"{method} {path}{'?' + q if q else ''} @{ws or '-'}"


# ---- recording the real answers (scratch Postgres, shared mode) ----

#: (X-CC-Workspace, URL) of every read the walkthrough's pages make; `{x}` fields are filled from the recorded world.
CALLS = [(ws, url) for ws, urls in (
    (None, ["/api/sources", "/api/auth/me", "/api/catalog/context", "/api/catalog/tree", "/api/workspaces", "/api/version",
            "/api/account/workspaces", "/api/account/workspaces/{ws}", "/api/account/principals",
            "/api/account/principals?kind=user", "/api/account/principals?kind=group", "/api/account/groups/{grp}",
            "/api/auth/users", "/api/admin/catalog/grants", "/api/account/tokens", "/api/account/tools",
            "/api/account/tool-access?days=7", "/api/account/tool-policy", "/api/account/settings", "/api/settings/story", "/api/config",
            "/api/features", "/api/guardrails/config", "/api/account/attribution", "/api/audit?limit=500",
            "/api/audit?limit=100", "/api/auth/audit?limit=200", "/api/account/workspaces/ws_default", "/api/w/{ws}/members",
            "/api/w/{ws}/tokens/all", "/api/account/cost?window=period", "/api/account/cost/{ws}?window=period",
            "/api/account/budgets", "/api/account/cost-settings", "/api/account/identity/settings",
            "/api/account/identity/group-mappings", "/api/account/identity/role-mappings",
            "/api/account/identity/break-glass", "/api/account/identity/service-principals",
            "/api/account/connectors", "/api/account/gateways", "/api/account/dataplane", "/api/account/a2a-agents",
            # /admin/namespaces and /admin/budgets read every namespace's node unscoped (no workspace header)
            "/api/catalog/nodes/{fin_ns}", "/api/catalog/nodes/{sup_ns}", "/api/catalog/nodes/ns_default",
            "/api/catalog/nodes/ns_unassigned", "/api/catalog/nodes/{fin_cat}", "/api/catalog/nodes/{sup_cat}",
            "/api/catalog/nodes/cat_default", "/api/catalog/nodes/cat_legacy",
            # /admin/grants reads every node's grants unscoped
            "/api/catalog/nodes/{fin_cat}/grants", "/api/catalog/nodes/{sup_cat}/grants",
            "/api/catalog/nodes/cat_default/grants", "/api/catalog/nodes/cat_legacy/grants",
            "/api/catalog/nodes/{fin_ns}/grants", "/api/catalog/nodes/{sup_ns}/grants",
            "/api/catalog/nodes/ns_default/grants", "/api/catalog/nodes/ns_unassigned/grants",
            # release-5..7 reads (capability gate)
            "/api/capabilities/effective"]),
    ("{ws}", ["/api/sources", "/api/path-split?since={since}", "/api/catalog/context", "/api/catalog/tree", "/api/version", "/api/w/{ws}/summary",
              "/api/w/{ws}/tokens", "/api/w/{ws}/tokens/all", "/api/w/{ws}/members", "/api/w/{ws}/tools",
              "/api/w/{ws}/mcp-servers", "/api/w/{ws}/tool-access?days=7", "/api/advisor/top", "/api/ask-first?hours=24", "/api/guard/restart", "/api/guard/settings",
              "/api/guard/summary?days=7", "/api/llm-usage/cache-health?hours=24", "/api/llm-usage?hours=24",
              "/api/overview?since={since}", "/api/runs?since={since}&limit=500&sort=recent", "/api/runs?since={since}&limit=500", "/api/rules/analytics?range=7d", "/api/runs/{run}",
              "/api/runs/{run}/guard", "/api/guard/stops", "/api/rules", "/api/catalog/nodes/org_default",
              "/api/catalog/nodes/{fin_cat}", "/api/catalog/nodes/{fin_ns}", "/api/catalog/assets/{tool}",
              "/api/catalog/assets/{prompt}", "/api/catalog/nodes/{fin_cat}/grants",
              "/api/catalog/nodes/{fin_ns}/grants", "/api/account/principals",
              "/api/rules/channels", "/api/rules/firings?limit=200", "/api/w/{ws}/budget", "/api/w/{ws}/agents", "/api/w/{ws}/projects",
              "/api/quality-alerts?limit=20", "/api/series?metric=spend&range=24h",
              "/api/series?metric=latency&range=24h", "/api/series?metric=evaluation&range=24h",
              "/api/runs/{run}/requests", "/api/runs/{run}/flight-recorder", "/api/data-handled?days=7&compare=true",
              "/api/catalog/nodes/org_default/home", "/api/catalog/nodes/{fin_cat}/home",
              "/api/catalog/nodes/{fin_ns}/home", "/api/audit?limit=100", "/api/audit?limit=500", "/api/account/tokens",
              # the pages of the workspace navigation beyond Overview / Runs / Guard
              "/api/content-storage", "/api/runs/{run}/warnings", "/api/runs?limit=30", "/api/safety",
              "/api/audit?limit=50", "/api/moderation", "/api/agent-analytics?hours=720", "/api/spans?limit=50",
              "/api/evaluation?range=24h", "/api/evaluation?range=7d", "/api/ab-tests?limit=100",
              "/api/compression-breakdown?range=24h", "/api/compression/scope?range=24h", "/api/connect", "/api/connect/routing",
              "/api/connect/clients/config", "/api/connect/clients/versions",  # Clients & routing editor (load calls)
              "/api/connect/upstreams/config", "/api/connect/upstreams/versions",  # upstreams editor (load calls, config admins)
              "/api/series?metric=tokens_saved&range=24h",
              "/api/dictionary", "/api/reliability?range=24h", "/api/series?metric=errors&range=24h",
              "/api/runs?limit=200&sort=cost", "/api/llm-usage?hours=168", "/api/runs?limit=5",
              "/api/eta/live", "/api/runs/{run}/eta",
              # the Incidents page (detector off, empty database)
              "/api/incidents", "/api/anomaly/status", "/api/expectations",
              # release-5..7 reads: capability gate, guard graphs, running rows, time use, eval, clients, shadow
              "/api/capabilities/effective", "/api/approvals?view=pending", "/api/clients?days=1", "/api/clients?days=7",
              "/api/clients?hours=24", "/api/compression/shadow?range=24h", "/api/eval/production?hours=24",
              "/api/guard/series?kind=firings&range=7d", "/api/guard/series?kind=secrets&range=7d",
              "/api/guard/series?kind=tools&range=7d", "/api/quality-alerts?limit=20&range=24h", "/api/runs/running",
              "/api/runs/stale?minutes=5", "/api/time-use/daily?days=7", "/api/usage/settings",
              # release-7 reads: eval overview, platform status, stuck alerts, finding states (keys and ev as the pages send them)
              "/api/eval/overview", "/api/platform/status", "/api/alerts/stuck?state=open&days=7",
              "/api/findings/state?keys=approvals-unknown%3A{ws}%2Clow-coverage%3A{ws}%3A24h&ev=no-backend&ev=band%3D0",
              "/api/findings/state?keys=no-budget%3Aorg_default&ev=1+schema+with+spend+and+no+budget",
              "/api/findings/state?keys=no-budget%3A{fin_cat}&ev=1+schema+with+spend+and+no+budget",
              "/api/findings/state?keys=nobudget-ns_payroll%3Ans_payroll&ev=Payroll+has+spend+%28%240.42%29+but+no+budget",
              # release-10 read: the Runs page operations queue (ops O3, default view)
              "/api/runs/ops?view=needs-me",
              # release-12 reads: task readiness R5 (the LLM spend panel's readiness line, the Settings readiness panel)
              "/api/readiness/summary?hours=24", "/api/settings/readiness",
              # protection-settings read: the workspace Settings Protection panel
              "/api/settings/protection"]),
    # reads of the shell and pages added since the fixture was recorded: profile, org tree, scope prefs, onboarding, rollups
    (None, [
              "/api/account/delegations?scope_kind=org",
              "/api/account/department-budgets",
              "/api/account/levels",
              "/api/account/org-tree",
              "/api/account/role-assignments",
              "/api/account/roles",
              "/api/account/sample-org",
              "/api/account/scope-prefs",
              "/api/account/split-by-client?source=ws_default",
              "/api/admin/users",
              "/api/audit?limit=500&scopes=1",
              "/api/catalog/nodes/cat_default/history?limit=50",
              "/api/catalog/nodes/cat_default/home",
              "/api/catalog/nodes/cat_default/people",
              "/api/catalog/nodes/org_default",
              "/api/connect",
              "/api/data-handled?days=7&compare=true",
              "/api/findings/state?keys=no-grants%3Acat_default&ev=No+one+has+access+to+Default",
              "/api/profile", "/api/profile/api-keys",
              "/api/settings/instance",]),
    # the org tree opened on its department, the people pages, the eval trend sparklines
    (None, ["/api/account/org-tree?parent=dep_2b99350e0db97ad0cbcb55c20ee8bafa", "/api/account/org-tree?select=org_default",
            "/api/account/org-tree?select=org_default&tab=members", "/api/account/users/admin/access",
            "/api/account/users/test/access", "/api/account/users/tester/access", "/api/account/users/{member}/access"]),
    ("{ws}", ["/api/account/org-tree?parent=dep_2b99350e0db97ad0cbcb55c20ee8bafa",
              "/api/eval/trends?metric=answer_relevancy&window=28d&bucket=1d", "/api/eval/trends?metric=cache_read_share&window=28d&bucket=1d", "/api/eval/trends?metric=no_rework&window=28d&bucket=1d", "/api/eval/trends?metric=plan_adherence&window=28d&bucket=1d", "/api/eval/trends?metric=step_efficiency&window=28d&bucket=1d", "/api/eval/trends?metric=task_completion&window=28d&bucket=1d", "/api/eval/trends?metric=tool_call_correctness&window=28d&bucket=1d", "/api/eval/trends?metric=tool_call_validity&window=28d&bucket=1d", "/api/eval/trends?metric=tool_success&window=28d&bucket=1d", "/api/eval/trends?metric=trajectory_match&window=28d&bucket=1d"]),
    ("{ws}", [
              "/api/account/org-tree",
              "/api/account/sample-org",
              "/api/account/scope-prefs",
              "/api/actions",
              "/api/anomaly/detections",
              "/api/anomaly/ladder",
              "/api/catalog/health",
              "/api/catalog/levels",
              "/api/catalog/rollup",
              "/api/eval/agentic-summary?window=7d",
              "/api/eval/agentic-summary?window=7d&namespace={fin_ns}",
              "/api/eval/agentic-summary?window=7d&namespace={fin_ns}&offset=7d",
              "/api/eval/drift?hours=24&baseline_days=7",
              "/api/eval/production?hours=720",
              "/api/eval/runs",
              "/api/features/control",
              "/api/me/view-scopes?page=cost",
              "/api/me/view-scopes?page=guard",
              "/api/me/view-scopes?page=offline-eval",
              "/api/me/view-scopes?page=overview",
              "/api/me/view-scopes?page=quality",
              "/api/me/view-scopes?page=runs",
              "/api/onboarding",
              "/api/rules/activity?range=30d&ids=builtin.session_usd%2Cbuiltin.session_usd.block%2Cbuiltin.subagent_usd%2Cbuiltin.subagent_usd.block%2Cbuiltin.day_usd%2Cbuiltin.day_usd.block%2Cbuiltin.session_turns%2Cbuiltin.session_turns.block%2Cbuiltin.loop%2Cbuiltin.loop.block%2Cbuiltin.no_progress%2Cbuiltin.no_progress.block%2Cbuiltin.cache_loss_usd%2Cbuiltin.cache_loss_usd.block%2Cbuiltin.stopped%2Cbuiltin.moderation.hate%2Cbuiltin.moderation.harassment%2Cbuiltin.moderation.sexual%2Cbuiltin.moderation.sexual_minors%2Cbuiltin.moderation.violence%2Cbuiltin.moderation.self_harm%2Cbuiltin.moderation.extremism%2Cbuiltin.moderation.weapons%2Cbuiltin.moderation.drugs",
              "/api/runs/{run}/signals",
              "/api/runs?limit=50&sort=recent&paginate=true&offset=0",
              "/api/scope/pipeline-graph?run={run}&range=all",
              "/api/series?metric=anomalies&range=24h",
              "/api/series?metric=anomalies&range=7d",
              "/api/series?metric=evaluation&range=7d",
              "/api/series?metric=held&range=24h",
              "/api/series?metric=held&range=7d",
              "/api/series?metric=latency&range=7d",
              "/api/series?metric=overhead&range=24h",
              "/api/series?metric=overhead&range=7d",
              "/api/series?metric=spend&range=7d",
              "/api/settings/evaluation/quality",
              "/api/settings/instance",
              "/api/w/{ws}/agent-proposals",
              "/api/w/{ws}/agent-status",
              "/api/w/{ws}/resource-use",
              "/api/workbench/runs/{run}/workflow-version",
              "/v1/debug/paused",]),
    # reads of the Account console pages that had no stop (Account > organization pages, Settings pages, Control tower)
    (None, ["/api/account/departments", "/api/account/custom-roles", "/api/account/access-reviews",
            "/api/account/reconcile/schema", "/api/account/reconcile/imports", "/api/account/capmesh",
            "/api/account/capmesh/capabilities", "/api/switchboard", "/api/features/control", "/api/onboarding",
            "/api/models/schema", "/api/models/bindings", "/api/models/connections", "/api/extensions",
            "/api/posture/agentic", "/api/config/overview", "/api/settings/evaluation", "/api/platform/status",
            "/api/anomaly/status", "/api/config/otel", "/api/config/telemetry-catalog", "/api/telemetry/schema",
            "/api/telemetry/schema/options", "/api/telemetry/schema/me", "/api/content-storage", "/api/compliance",
            "/api/privacy-mode", "/api/privacy/reident", "/api/me/view-scopes?page=control-tower",
            "/api/monitor/options", "/api/monitor/org?window=7d", "/api/monitor/insights?window=7d",
            "/api/monitor/alert-states", "/api/account/access-reviews/{review}",
            "/api/account/departments/" + DEPT + "/delegations", "/api/account/departments/" + DEPT + "/policy",
            "/api/account/scope-options", "/api/account/key-management", "/api/usage/settings",
            "/api/monitor/departments/" + DEPT + "?window=7d"]),
    # reads of the workspace pages that had no stop (Monitor, Applications, run execution, Cost overview, Offline evaluation tabs, Coverage)
    ("{ws}", ["/api/me/view-scopes?page=control-tower", "/api/monitor/options", "/api/monitor/workspaces/{ws}?window=7d",
              "/api/monitor/alert-states", "/api/w/{ws}/agent-registry", "/api/w/{ws}/application-proposals",
              "/api/w/{ws}/applications", "/api/runs/{run}/execution", "/api/dashboards?page=cost", "/api/dashboards/schema", "/api/dashboards/curated%3Acost",
              "/api/quality-ab/options", "/api/quality-ab/budget", "/api/quality-ab/runs", "/api/ab-tests?limit=20",
              "/api/ab/summary", "/api/quality-ab/agreement", "/api/datasets", "/api/eval/datasets",
              "/api/eval/review/queue?mode=golden&limit=1", "/api/eval/review/queue?mode=golden",
              "/api/eval/review/reviewers", "/api/eval/review/options", "/api/eval/probes/library", "/api/eval/probes/runs",
              "/api/eval/redteam/schema", "/api/eval/simulate/schema",
              "/api/governance/coverage?days=30&group_by=workspace", "/api/governance/coverage?days=30&group_by=application",
              "/api/w/{ws}/governance/capability-coverage"]),
    # reads of Connect your first agent (the provider-key status; last-seen is keyed without its `since`)
    ("{ws}", ["/api/connect/provider-keys", "/api/connect/last-seen?since=0"]),
    # the Setup screen (deployment mode, preset, adopters, export) on Connect your first agent and the Account console, and the
    # preset table of the Configuration page's preset picker (answers from the dashboard app on its default install)
    ("{ws}", ["/api/setup/mode", "/api/setup/preset", "/api/setup/adopters", "/api/setup/export"]),
    (None, ["/api/setup/mode", "/api/setup/preset", "/api/setup/adopters", "/api/setup/export", "/api/settings/presets", "/api/connect/last-seen?since=0"]),
) for url in urls]


#: Read after the Connectors and Compliance frameworks switches are turned on (off, both answer 404 and their pages show an
#: error): the Integrations and Compliance frameworks pages.
AFTER_SWITCHES = ["/api/compliance/frameworks", "/api/connectors", "/api/connectors/schema", "/api/connectors/status"]


def _record(dsn: str) -> dict:
    """Every answer of CALLS from the dashboard app in shared mode on the empty database `dsn`, with a world of two
    catalogs, a workspace bound to one, a group, a token, two runs (one LLM call), a tool, a prompt and a $50 blocking
    budget; random ids made stable."""
    import psycopg
    from _dash import auth, make_user, remote_client
    from context_compiler import catalog_store as store
    from context_compiler import workspace_store
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import Role, create_token
    from context_compiler.metrics.postgres import SCHEMA_SQL

    with psycopg.connect(dsn) as conn:
        conn.execute(SCHEMA_SQL)
        store.ensure_schema(conn)
        fin_cat = store.create_catalog(conn, "Finance", "setup")
        sup_cat = store.create_catalog(conn, "Support", "setup")
        fin_ns = store.create_namespace(conn, fin_cat, "Payroll", "setup")
        sup_ns = store.create_namespace(conn, sup_cat, "Tier 1", "setup")
        run, child = str(uuid.uuid4()), str(uuid.uuid4())
        for rid, parent, title in ((run, None, "Close the books"), (child, run, "reconcile ledger")):
            conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, title, model, requests, turns, input_tokens,"
                         " output_tokens, cost_usd) VALUES (%s, %s, %s, 'claude-sonnet-4-5', 3, 2, 1200, 300, 0.42)",
                         (rid, parent, title))
        store.assign_runs(conn, fin_ns, [run, child], "setup")
        conn.commit()
    app = server.create_app(dsn)
    member = make_user(app, Role.OPERATOR)
    with psycopg.connect(dsn) as conn:
        workspace_store.mirror_users(conn, [(member.name, Role.OPERATOR, True)], complete=False)
        conn.commit()
    client, admin = remote_client(app), auth(create_token("tester", Role.ADMIN))

    def call(method, url, body=None, ws=None):
        r = client.request(method, url, json=body, headers={**admin, **({"X-CC-Workspace": ws} if ws else {})})
        assert r.status_code in (200, 201), (url, r.status_code, r.text)
        return r.json()

    ws = call("POST", "/api/account/workspaces", {
        "name": "Finance", "description": "Money in and out",
        "bindings": [{"catalog": fin_cat, "access": "read_write"}],
        "runs_schema_id": fin_ns, "members": [member.name], "admins": ["tester"], "grant_runs_read": True})["id"]
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s, %s, 'tester')",
                     (run, ws))
        conn.execute("INSERT INTO cc_llm_usage (agent_id, model, input_tokens, cache_read_tokens, cache_write_tokens,"
                     " output_tokens, run_id, turn_seq, request_id) VALUES ('agent', 'claude-sonnet-4-5', 1200, 0,"
                     " 0, 300, %s, 1, '00000000-0000-4000-8000-0000000000e1')", (run,))
        conn.commit()
    call("PUT", f"/api/account/budgets/{ws}", {"limit_usd": "50.00", "warn_pct": 80, "enforce": "block"})
    grp = call("POST", "/api/account/groups", {"name": "Ops"})["id"]
    call("PUT", f"/api/account/groups/{grp}/members/{member.name}", {})
    minted = call("POST", f"/api/w/{ws}/tokens", {"name": "laptop", "expires_days": 90}, ws=ws)
    token, secret = minted["token_id"], minted["token"]
    tool = call("POST", "/api/account/tools", {"namespace_id": fin_ns, "kind": "tool", "name": "refund_payment",
                                                "description": "Refunds a card payment"})["asset_id"]
    prompt = call("POST", "/api/admin/catalog/assets", {
        "namespace_id": fin_ns, "kind": "prompt", "name": "payroll_prompt", "description": "Payroll summary"})["id"]
    call("PUT", "/api/admin/catalog/grants", {"principal": member.name, "scope": fin_cat, "privilege": "read"})
    review = call("POST", "/api/account/access-reviews", {"name": "Finance quarterly review", "scope_kind": "workspace",
                                                          "scope_id": ws})["review"]["id"]
    ids = {"ws": ws, "grp": grp, "fin_cat": fin_cat, "fin_ns": fin_ns, "sup_ns": sup_ns, "sup_cat": sup_cat, "run": run, "tool": tool, "prompt": prompt,
           "since": "2026-10-12T00:00:00.000Z", "member": member.name, "review": review}
    out = {}
    for w, url in CALLS:
        u = urlparse(url.format(**ids))
        w = w.format(**ids) if w else None
        r = client.get(u.path + ("?" + u.query if u.query else ""),
                       headers={**admin, **({"X-CC-Workspace": w} if w else {})})
        out[_key("GET", u.path, u.query, w)] = [r.status_code, r.json()]
    for name in ("CC_CONNECTORS", "CC_COMPLIANCE_FRAMEWORKS"):
        call("PUT", f"/api/settings/instance/{name}", {"value": "on"})
    for url in AFTER_SWITCHES:
        r = client.get(url, headers=admin)
        out[_key("GET", url, "", None)] = [r.status_code, r.json()]
    text = json.dumps(out, sort_keys=True)
    # the fixture is committed (a credential field is a string value; a {"can_change": true} object is not): the token itself (only its id and prefix may appear) and any hash never go in it
    assert secret not in text and secret.rsplit("_", 1)[-1] not in text, "the minted token is in a recorded answer"
    leak = re.search(r'.{80}"[a-z_]*(hash|password)[a-z_]*":\s*".{0,20}', text)
    assert not leak, f"a credential field is in an answer: {leak and leak.group(0)}"
    stable = {ws: WS, grp: GROUP, fin_cat: "cat_fin", sup_cat: "cat_sup", fin_ns: "ns_payroll", sup_ns: "ns_tier1",
              run: RUN, child: CHILD, tool: TOOL, prompt: PROMPT, token: TOKEN, review: REVIEW, member.name: "alice"}
    for old, new in stable.items():
        text = text.replace(old, new)
    return json.loads(text)


def _same_shape(a, b):
    """Two shapes agree; a list that is empty in one and filled in the other agrees too (a run that is "running" for a few
    minutes, a row that exists only while the world is fresh, is time, not structure)."""
    if isinstance(a, list) and isinstance(b, list):
        return not a or not b or (len(a) == len(b) and all(_same_shape(x, y) for x, y in zip(a, b)))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same_shape(a[k], b[k]) for k in a)
    return a == b


def _shape(v):
    if isinstance(v, dict):
        return {k: _shape(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_shape(x) for x in v]
    return "number" if isinstance(v, (int, float)) and not isinstance(v, bool) else type(v).__name__


@pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
def test_the_mocked_answers_are_the_python_api_answers(monkeypatch, tmp_path):
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    # The app mirrors its users file into the principals it lists: record on a users file of its own, seeded as
    # conftest seeds the shared one, not on the session's file that earlier tests' make_user calls have grown.
    from context_compiler.dashboard.auth import Role, UserStore
    users = tmp_path / "dashboard-users.json"
    monkeypatch.setenv("CC_DASHBOARD_USERS_PATH", str(users))
    store = UserStore(users)
    for name in ("admin", "test", "tester"):
        store.create_user(name, uuid.uuid4().hex, Role.ADMIN)
    from context_compiler.dashboard import server
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    monkeypatch.setenv("CC_PROXY_URL", "http://127.0.0.1:9")  # nothing listens: the sources route never reaches a real proxy
    with scratch_dsn("cc_walk") as dsn:
        fresh = _record(dsn)
    if os.environ.get("CC_RECORD_WALKTHROUGH") == "1":
        FIXTURE.write_text(json.dumps(fresh, indent=1, sort_keys=True) + "\n")
    recorded = json.loads(FIXTURE.read_text())
    assert sorted(fresh) == sorted(recorded), "the fixture holds exactly the recorded calls"
    for key in recorded:
        assert fresh[key][0] == recorded[key][0], key
        assert _same_shape(_shape(fresh[key][1]), _shape(recorded[key][1])), key


# ---- the walkthrough ----

class WalkApi:
    """Answers each /api call with its recorded answer; any other call is answered 503 and listed in `unmocked`."""

    def __init__(self, answers: dict):
        self.answers = answers
        self.unmocked: list = []
        self.served: list = []

    def handle(self, route, request):
        u = urlparse(request.url)
        if u.path == "/api/events":  # the live stream: open, no events
            return route.fulfill(status=200, content_type="text/event-stream", body="")
        if u.path == "/api/auth/permissions":  # the signed-in role's actions, as the Rust core decides them (not recorded)
            from context_compiler.dashboard import permissions
            who = {"sub": "tester", "role": "admin"}
            return route.fulfill(status=200, content_type="application/json",
                                 body=json.dumps({"role": "admin", "permissions": permissions.effective_permissions(who)}))
        key = _key(request.method, u.path, u.query, request.headers.get("x-cc-workspace"))
        if key not in self.answers:
            self.unmocked.append(key)
            return route.fulfill(status=503, content_type="application/json", body=json.dumps({"error": "No database"}))
        self.served.append(key)
        status, body = self.answers[key]
        return route.fulfill(status=status, content_type="application/json", body=json.dumps(body))


@pytest.fixture(scope="module")
def answers():
    return json.loads(FIXTURE.read_text())


@pytest.fixture(scope="module")
def browser():
    if not (STATIC / "index.html").is_file():
        pytest.fail("dashboard bundle missing: run `npm run build` in dashboard/")
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:  # noqa: BLE001 - the message says how to fix it
            pytest.fail(f"Chromium did not start ({type(e).__name__}): run `python -m playwright install chromium`")
        yield b
        b.close()


def _open(browser, api: WalkApi, path: str):
    page = browser.new_page()
    errors: list = []
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    def on_console(m):
        # the Run page's debug probe answers 404 debug_mode_off by design (the UI reads it as "debug is off"); the
        # browser logs every non-2xx fetch as a console error, so that one URL is not a page error
        if m.type == "error" and not m.location.get("url", "").endswith("/v1/debug/paused"):
            errors.append(f"console.{m.type}: {m.text}")
    page.on("console", on_console)
    page.add_init_script("localStorage.setItem('cc_auth_token', 'test-token')")
    page.route("**/*", lambda route, request: _serve(route, request, api))
    page.goto(BASE + path)
    return page, errors


def R(path, heading, testid, text, *, url=None, tab=None, tabs=None, clicks=()):
    """One walkthrough stop: `path` lands on `url` (default `path`) and shows the h1 `heading`, the element `testid`
    containing `text`; `tab` is the selected tab of `tabs` (every other one is not selected); `clicks` are in-page
    tabs to open, each (tab testid, panel text)."""
    return pytest.param({"path": path, "url": url or path, "heading": heading, "testid": testid, "text": text,
                         "tab": tab, "tabs": tabs or [], "clicks": list(clicks)}, id=path)


ACCOUNT_WS_TABS = ["overview", "members", "catalogs", "tokens"]
CATALOG_TABS = ["schemas", "workspaces", "permissions"]
TOOLS_TABS = ["registry", "access", "policy"]
COST_TABS = ["overview", "budgets", "settings"]
COST_WS_TABS = ["principals", "models", "daily"]
SETTINGS_TABS = ["general", "members", "catalogs", "tokens"]
EX = f"/w/{WS}/context-catalog"  # /explore redirects here (the Context catalog replaced the explorer)

ACCOUNT = [
    R("/account", "Organization tree", "breadcrumbs", "Organization", url="/account/organization?node=org_default"),
    R("/account/workspaces", "Workspaces", "workspaces-table", "Finance"),
    R(f"/account/workspaces/{WS}", "Finance", "account-ws-overview", "Payroll", tab="overview", tabs=ACCOUNT_WS_TABS),
    R(f"/account/workspaces/{WS}/overview", "Finance", "account-ws-overview", "Payroll", tab="overview",
      tabs=ACCOUNT_WS_TABS),
    R(f"/account/workspaces/{WS}/members", "Finance", "members-panel", "alice", tab="members", tabs=ACCOUNT_WS_TABS),
    R(f"/account/workspaces/{WS}/catalogs", "Finance", "bindings-panel", "Finance", tab="catalogs",
      tabs=ACCOUNT_WS_TABS),
    R(f"/account/workspaces/{WS}/tokens", "Finance", "tokens-table", "laptop", tab="tokens", tabs=ACCOUNT_WS_TABS),
    R("/account/users", "Users", "account-users", "alice"),
    R("/account/groups", "Groups", "account-groups", "Ops"),
    R(f"/account/groups/{GROUP}", "Ops", "account-group", "alice"),
    R("/account/catalogs", "Catalog settings", "account-catalogs", "Support"),
    R("/account/catalogs/cat_fin", "Finance", "account-catalog", "Payroll", tab="schemas", tabs=CATALOG_TABS),
    R("/account/catalogs/cat_fin/schemas", "Finance", "account-catalog", "Payroll", tab="schemas", tabs=CATALOG_TABS),
    R("/account/catalogs/cat_fin/workspaces", "Finance", "account-catalog", "read/write", tab="workspaces",
      tabs=CATALOG_TABS),
    R("/account/catalogs/cat_fin/permissions", "Finance", "account-catalog", "alice", tab="permissions",
      tabs=CATALOG_TABS),
    R("/account/tokens", "Tokens", "account-tokens", "laptop"),
    R("/account/tools", "Tools", "account-tools-registry", "refund_payment", tab="registry", tabs=TOOLS_TABS),
    R("/account/tools/registry", "Tools", "account-tools-registry", "refund_payment", tab="registry", tabs=TOOLS_TABS),
    R("/account/tools/access", "Tools", "account-tools-access", "Last 7 days", tab="access", tabs=TOOLS_TABS),
    R("/account/tools/policy", "Tools", "account-tools-policy", "Unregistered tools are allowed", tab="policy",
      tabs=TOOLS_TABS),
    R("/account/cost", "Cost", "cost-table", "Finance", tab="overview", tabs=COST_TABS),
    R("/account/cost/overview", "Cost", "cost-table", "$50.00", tab="overview", tabs=COST_TABS),
    R("/account/cost/budgets", "Cost", "budgets-table", "block", tab="budgets", tabs=COST_TABS),
    R("/account/cost/settings", "Cost", "cost-fail-line", "fail open", tab="settings", tabs=COST_TABS),
    R(f"/account/cost/w/{WS}", "Finance", "cost-ws-principals", "tester", tab="principals", tabs=COST_WS_TABS),
    R(f"/account/cost/w/{WS}/principals", "Finance", "cost-ws-budget", "$50.00", tab="principals",
      tabs=COST_WS_TABS),
    R(f"/account/cost/w/{WS}/models", "Finance", "cost-ws-models", "claude-sonnet-4-5", tab="models",
      tabs=COST_WS_TABS),
    R(f"/account/cost/w/{WS}/daily", "Finance", "cost-ws-daily", "-", tab="daily", tabs=COST_WS_TABS),
    R("/account/settings", "Setup", "setup-story", "All settings"),  # the settings story (old stack: AllSettings, /account/settings/all)
    R("/account/settings/all", "Organization settings", "account-settings", "Proxy configuration"),
    R("/account/audit", "Audit", "audit-log", "tool_register"),
    R("/account/identity", "Identity", "account-identity", "Break-glass accounts"),
    R("/account/connectors", "Data connectors", "account-connectors", "No connectors yet."),
    R("/account/gateways", "Gateways", "gateways-table", "No gateways"),
    R("/account/data-plane", "Data plane", "dataplane-summary", "replica"),
    R("/account/agents", "Agents", "account-agents-a2a", "No A2A agents registered"),
    R("/account/agents/a2a", "Agents", "account-agents-a2a", "No A2A agents registered"),
    R("/account/home", "Organization tree", "breadcrumbs", "Organization", url="/account/organization?node=org_default"),
    R("/account/organization", "Organization tree", "breadcrumbs", "Organization", url="/account/organization?node=org_default"),
    R("/account/departments", "Departments", "department-setup", "Everything is in the default department"),
    R(f"/account/departments/{DEPT}/monitor", "", "monitor-department", "Healthy"),
    R("/account/monitor", "Control tower", "monitor-org", "Organization"),
    R("/account/roles", "Roles", "roles-matrix", "What it does"),
    R("/account/access-reviews", "Access reviews", "account-access-reviews", "Start an access review"),
    R(f"/account/access-reviews/{REVIEW}", "Access review", "review-detail", "alice"),
    R("/account/catalogs/cat_fin/schemas/ns_payroll", "Payroll", "account-namespace", "ns_payroll"),
    R("/account/collections", "Catalog settings", "account-catalogs", "Support", url="/account/catalogs"),
    R("/account/reconciliation", "Reconciliation", "account-reconciliation", "Compare a provider usage export"),
    R("/account/capabilities", "CapMesh registry", "account-capabilities", "CapMesh registry settings"),
    R("/account/capmesh", "CapMesh registry", "account-capabilities", "CapMesh registry settings", url="/account/capabilities"),
    R("/account/features", "Features", "account-features", "Every capability that can be turned on or off"),
    R("/account/get-started", "Get started", "onboarding-root", "Secure your sign-in"),
    R("/account/extensions", "Extensions", "account-extensions", "Extensions add connectors"),
    R("/account/compliance-frameworks", "Compliance frameworks", "account-compliance-frameworks", "Readiness against the controls"),
    R("/account/agentic-posture", "Agentic security posture", "account-agentic-posture", "OWASP"),
    R("/account/integrations", "Integrations", "account-integrations", "Choose where telemetry"),
    R("/account/data-connectors", "Data connectors", "account-connectors", "No connectors yet.", url="/account/connectors"),
    # the instance Settings pages of the Account console (shared mode)
    R("/account/configuration", "", "settings-page", "Configuration"),
    R("/account/setup", "Setup", "setup-page", "Deployment mode"),
    R("/account/incident-detector", "Incident detector", "incident-detector-page", "The detector is switched off"),
    R("/account/telemetry", "", "settings-page", "Telemetry export"),
    R("/account/privacy", "", "settings-page", "Content privacy"),
    R("/account/no-such-page", "Organization tree", "breadcrumbs", "Organization", url="/account/organization?node=org_default"),
]

WORKSPACE = [
    R(f"/w/{WS}", "Overview", "budget-tile", "$50.00"),
    R(f"/w/{WS}/runs", "Runs", "breadcrumbs", "Runs"),
    R(f"/w/{WS}/runs/{RUN}", "Close the books", "breadcrumbs", "Runs"),
    R(f"/w/{WS}/guard", "Safety", "breadcrumbs", "Safety", tab="rules", tabs=["rules", "channels", "firings"],
      clicks=[("tab-channels", "Channels"), ("tab-firings", "Firings")]),
    R(f"/w/{WS}/playground", "Prompt Playground", "breadcrumbs", "Playground", url=f"/w/{WS}/connect/playground"),
    R(f"/w/{WS}/connect/playground", "Prompt Playground", "breadcrumbs", "Playground"),
    R(f"/w/{WS}/runs/heatmap", "Runs heatmap", "breadcrumbs", "Heatmap"),
    R(f"/w/{WS}/runs/{RUN}/replay", "Replay with another model", "breadcrumbs", "Run"),
    R(f"/w/{WS}/runs/{RUN}/provenance", "Run provenance", "breadcrumbs", "Run"),
    R(f"/w/{WS}/incidents", "Incidents", "breadcrumbs", "Incidents"),
    R(f"/w/{WS}/incidents/{RUN}", RUN, "breadcrumbs", "Finance"),
    R(f"/w/{WS}/security", "", "breadcrumbs", "Security", url=f"/w/{WS}/guard/security"),
    R(f"/w/{WS}/guard/security", "", "breadcrumbs", "Security"),
    R(f"/w/{WS}/finsecops", "", "breadcrumbs", "Combined view", url=f"/w/{WS}/cost/combined"),
    R(f"/w/{WS}/cost/combined", "", "breadcrumbs", "Combined view"),
    R(f"/w/{WS}/evaluation", "Quality", "breadcrumbs", "Quality", url=f"/w/{WS}/quality"),
    R(f"/w/{WS}/quality/results", "Quality", "breadcrumbs", "Quality", url=f"/w/{WS}/quality"),
    # bare /quality opens the observed Dashboard (first tab, plan 2026-11-12; empty world: its one-line empty state);
    # the Evaluation front door (start-here section) moved to /quality/overview
    R(f"/w/{WS}/quality", "Quality", "breadcrumbs", "Quality"),
    R(f"/w/{WS}/quality/overview", "Offline evaluation", "breadcrumbs", "Offline", url=f"/w/{WS}/offline-eval/overview"),
    R(f"/w/{WS}/compression", "Cost", "breadcrumbs", "Savings", url=f"/w/{WS}/cost/savings"),
    R(f"/w/{WS}/cost/savings", "Cost", "breadcrumbs", "Savings"),
    R(f"/w/{WS}/cost", "Cost", "breadcrumbs", "Cost and savings"),
    R(f"/w/{WS}/connect", "", "connect-page", "Address agents use"),
    R(f"/w/{WS}/connect/first-agent", "Connect your first agent", "first-agent-stepbar", "Provider key"),
    R(f"/w/{WS}/connect/routing", "", "clients-test", "Which client would this request use?"),
    R(f"/w/{WS}/reliability", "", "breadcrumbs", "Reliability", url=f"/w/{WS}/quality/reliability"),
    R(f"/w/{WS}/quality/reliability", "", "breadcrumbs", "Reliability"),
    R(f"/w/{WS}/anomalies", "Anomalies", "breadcrumbs", "Anomaly feed", url=f"/w/{WS}/incidents/feed"),
    R(f"/w/{WS}/incidents/feed", "Anomalies", "breadcrumbs", "Anomaly feed"),
    R(f"/w/{WS}/insights", "Insights", "insights-page", "Insights", url=f"/w/{WS}#suggestions"),
    R(EX, "Context catalog", "breadcrumbs", "Context catalog"),
    R(f"{EX}/org_default", "Workspace catalogs", "explorer-catalogs", "Finance", tab="catalogs"),
    R(f"{EX}/cat_fin", "Finance", "explorer-schemas", "Payroll", tab="schemas",
      tabs=["schemas", "overview", "permissions"]),
    R(f"{EX}/cat_fin/overview", "Finance", "explorer-overview", "Spend this month", tab="overview",
      tabs=["schemas", "overview", "permissions"]),
    R(f"{EX}/cat_fin/permissions", "Finance", "explorer-permissions", "alice", tab="permissions",
      tabs=["schemas", "overview", "permissions"]),
    R(f"{EX}/ns_payroll", "Payroll", "explorer-assets", "refund_payment", tab="assets",
      tabs=["assets", "overview", "permissions"]),
    R(f"{EX}/ns_payroll/overview", "Payroll", "explorer-overview", "Assets by kind", tab="overview",
      tabs=["assets", "overview", "permissions"]),
    R(f"{EX}/ns_payroll/permissions", "Payroll", "explorer-permissions", "alice", tab="permissions",
      tabs=["assets", "overview", "permissions"]),
    R(f"{EX}/{TOOL}", "refund_payment", "asset-overview", "Refunds a card payment", tab="overview",
      tabs=["overview", "usage", "permissions"]),
    R(f"{EX}/{TOOL}/usage", "refund_payment", "asset-usage", "refund_payment", tab="usage",
      tabs=["overview", "usage", "permissions"]),
    R(f"{EX}/{TOOL}/permissions", "refund_payment", "explorer-permissions", "alice", tab="permissions",
      tabs=["overview", "usage", "permissions"]),
    R(f"{EX}/{PROMPT}", "payroll_prompt", "asset-overview", "Payroll summary", tab="overview",
      tabs=["overview", "permissions"]),
    R(f"{EX}/{PROMPT}/permissions", "payroll_prompt", "explorer-permissions", "alice", tab="permissions",
      tabs=["overview", "permissions"]),
    R(f"/w/{WS}/catalog/ns_payroll/overview", "Payroll", "explorer-overview", "Assets by kind",
      url=f"{EX}/ns_payroll/overview", tab="overview", tabs=["assets", "overview", "permissions"]),
    R(f"/w/{WS}/tools", "Tools", "ws-tools-registered", "refund_payment"),
    R(f"/w/{WS}/agents", "Agents", "workspace-agents", "No A2A agents in this workspace"),
    R(f"/w/{WS}/projects", "Projects", "projects-page", "Personal project"),
    R(f"/w/{WS}/settings", "Settings", "ws-general", "Money in and out", tab="general", tabs=SETTINGS_TABS),
    R(f"/w/{WS}/settings/general", "Settings", "ws-general", "Money in and out", tab="general", tabs=SETTINGS_TABS),
    R(f"/w/{WS}/settings/members", "Settings", "members-panel", "alice", tab="members", tabs=SETTINGS_TABS),
    R(f"/w/{WS}/settings/catalogs", "Settings", "bindings-panel", "Finance", tab="catalogs", tabs=SETTINGS_TABS),
    R(f"/w/{WS}/settings/tokens", "Settings", "tokens-table", "laptop", tab="tokens", tabs=SETTINGS_TABS),
    R(f"/w/{WS}/explore/ns_payroll", "Payroll", "explorer-assets", "refund_payment", url=f"{EX}/ns_payroll"),
    R(f"/w/{WS}/data-catalog/ns_payroll", "Payroll", "explorer-assets", "refund_payment", url=f"{EX}/ns_payroll"),
    R(f"/w/{WS}/monitor", "Actions", "catalog-health", "No registered assets yet"),
    R(f"/w/{WS}/connect/applications", "Connect an agent", "connect-hub", "Applications"),
    R(f"/w/{WS}/runs/{RUN}/execution", "", "exec-tree", "Model call"),
    R(f"/w/{WS}/quality/setups", "Offline evaluation", "offline-eval-hub", "Compare setups", url=f"/w/{WS}/offline-eval/setups"),
    R(f"/w/{WS}/quality/runs", "Offline evaluation", "offline-eval-hub", "Compare runs", url=f"/w/{WS}/offline-eval/runs"),
    R(f"/w/{WS}/quality/datasets", "Offline evaluation", "offline-eval-hub", "No datasets yet", url=f"/w/{WS}/offline-eval/datasets"),
    R(f"/w/{WS}/quality/review", "Offline evaluation", "offline-eval-hub", "Approve goldens", url=f"/w/{WS}/offline-eval/review"),
    R(f"/w/{WS}/quality/probes", "Offline evaluation", "offline-eval-hub", "Check whether your own agent behaves safely", url=f"/w/{WS}/offline-eval/probes"),
    R(f"/w/{WS}/offline-eval/probes", "Offline evaluation", "offline-eval-hub", "Check whether your own agent behaves safely"),
    R(f"/w/{WS}/offline-eval/review", "Offline evaluation", "offline-eval-hub", "Approve goldens"),
    R(f"/w/{WS}/quality/judges", "Quality", "breadcrumbs", "Quality", url=f"/w/{WS}/quality"),
    R(f"/w/{WS}/quality/rules", "Quality", "breadcrumbs", "Quality", url=f"/w/{WS}/quality"),
    R(f"/w/{WS}/quality/collections", "Quality", "breadcrumbs", "Quality", url=f"/w/{WS}/quality"),
    R(f"/w/{WS}/quality/judge-log", "Quality", "breadcrumbs", "Quality", url=f"/w/{WS}/quality"),
    R(f"/w/{WS}/governance/coverage", "Enforcement coverage", "coverage-page", "The share of recorded model calls"),
    R(f"/w/{WS}/no-such-page", "Overview", "breadcrumbs", "Finance", url=f"/w/{WS}"),
]

ADMIN = [
    R("/admin", "Admin console", "admin-home", "shared"),
    R("/admin/users", "Users", "breadcrumbs", "Users", url="/account/users"),
    R("/admin/namespaces", "Namespaces", "admin-namespaces", "Payroll"),
    R("/admin/grants", "Grants", "admin-grants", "alice"),
    R("/admin/budgets", "Budgets", "admin-budgets", "Payroll"),
    R("/admin/audit", "Audit", "admin-audit", "tool_register"),
    R("/admin/no-such-page", "Admin console", "admin-home", "shared", url="/admin"),
]


@pytest.mark.parametrize("stop", ACCOUNT + WORKSPACE + ADMIN)
def test_every_console_page_and_tab_renders(browser, answers, stop):
    api = WalkApi(answers)
    page, errors = _open(browser, api, stop["path"])
    expect(page).to_have_url(BASE + stop["url"])
    if stop["heading"]:
        expect(page.get_by_role("heading", name=stop["heading"], exact=True).first).to_be_visible()
    expect(page.get_by_test_id(stop["testid"]).first).to_contain_text(stop["text"])
    for t in stop["tabs"]:
        expect(page.get_by_test_id(f"tab-{t}")).to_have_attribute("aria-selected", str(t == stop["tab"]).lower())
    for testid, text in stop["clicks"]:
        page.get_by_test_id(testid).click()
        expect(page.get_by_test_id(testid)).to_have_attribute("aria-selected", "true")
        expect(page.get_by_role("main")).to_contain_text(text)
    page.wait_for_load_state("networkidle")  # every call the page makes has been made and answered
    assert page.get_by_text("Something went wrong").count() == 0
    for absent in ("workspace-not-found", "account-refused", "admin-refused", "explorer-not-found", "no-workspace"):
        assert page.get_by_test_id(absent).count() == 0, absent
    assert api.unmocked == [], f"requests to unmocked routes: {api.unmocked}"
    assert api.served, "the page read its data from the mocked API"
    assert errors == [], errors
    page.close()


def test_the_workspaces_table_fills_every_column(browser, answers):
    """/account/workspaces shows each workspace's bound catalogs and creation day from the list answer (no "—")."""
    api = WalkApi(answers)
    page, errors = _open(browser, api, "/account/workspaces")
    row = page.get_by_test_id("workspaces-table").locator("tbody tr", has_text="Finance")
    expect(row).to_contain_text(re.compile(r"\d{4}-\d{2}-\d{2}"))
    page.wait_for_load_state("networkidle")
    cells = row.locator("td").all_inner_texts()
    heads = [h.strip().upper() for h in page.get_by_test_id("workspaces-table").locator("thead th").all_inner_texts()]
    assert "—" not in cells and cells[heads.index("CATALOGS")].strip() == "1", (heads, cells)
    assert api.unmocked == [] and errors == [], (api.unmocked, errors)
    page.close()


def test_an_unmocked_call_fails_the_walkthrough_with_its_key(browser, answers):
    """The strict mock is what makes a page's "0 requests to unmocked routes" mean something: drop one recorded
    answer and the page's call to it is reported by key (and the page shows the server's error, not a crash)."""
    api = WalkApi({k: v for k, v in answers.items() if k != "GET /api/account/tools @-"})
    page, _errors = _open(browser, api, "/account/tools")
    expect(page.get_by_test_id("account-tools-registry")).to_contain_text("No database")
    page.wait_for_load_state("networkidle")
    assert api.unmocked == ["GET /api/account/tools @-"]
    assert page.get_by_test_id("account-tools-registry").get_by_text("refund_payment").count() == 0
    assert page.get_by_text("Something went wrong").count() == 0
    page.close()


# ---- the walkthrough covers every route ----

def _between(text: str, start: str, end: str) -> str:
    i = text.index(start)
    return text[i:text.index(end, i)]


def _pattern(base: str, route: str) -> re.Pattern:
    if route == "":
        return re.compile("^" + re.escape(base) + "$")
    parts = [".*" if p == "*" else "[^/]+" if p.startswith(":") else re.escape(p) for p in route.split("/")]
    return re.compile("^" + re.escape(base) + "/" + "/".join(parts) + "$")


#: Routes added by the navigation rework (IA ledger, dashboard/ia-data) that have no walkthrough stop yet: their reads are
#: not in the recorded world. The set is exact: a NEW route without a stop fails the test below, and a route listed here that
#: gains a stop (or a hubMount entry) fails it too, so the entry is removed. Add a stop (and its reads to CALLS) to shrink it.
KNOWN_WITHOUT_STOP = frozenset({
    "/account/models",  # answers 403 workspace_required: the Account console names no workspace and the model-connection reads are per workspace, so the page shows its error, not its content
    "/account/evaluation",  # answers 403 workspace_required (evaluation settings are per workspace; the Account console names none), the page shows its error
    "/account/telemetry/schema",  # answers 403 workspace_required (the telemetry schema is per workspace; the Account console names none)
    "/account/telemetry/me",  # answers 403 workspace_required (a person's telemetry settings are per workspace; the Account console names none)
    "/account/privacy/custody",  # answers 403 workspace_required (re-identification custody is per workspace; the Account console names none)
    "/w/ws_fin/prompts",  # the prompt registry page (Task 8): its reads are not in the recorded world yet
    "/w/ws_fin/cost/overview",  # its widget dashboard POSTs /api/widgets/query once per widget; the recorded world keys answers by method, path and query, not body
})

def test_the_walkthrough_visits_every_account_workspace_and_admin_route():
    """Every <Route> of the workspace area and the Account console in App.jsx (index and catch-all included), each
    R1 admin route, and every workspace navigation page (shell.js workspaceNav, with its PAGE_ROUTES sub-routes such
    as runs/:runId) has a walkthrough stop: a route added without one fails here. The other PAGE_ROUTES are R1 pages
    outside the workspace navigation (test_shell_browser.py and test_workspace_browser.py render them)."""
    app = APP_JSX.read_text()
    shell = (APP_JSX.parent / "shell.js").read_text()
    route = re.compile(r'<Route\s+(?:key="[^"]*"\s+)?(index|path="([^"]*)")')
    account = _between(app, "function AccountArea(", "function LegacyToWorkspace(")
    areas = {f"/w/{WS}": _between(app, "function WorkspaceArea(", "function AccountArea("),
             "/admin": _between(account, "{admin ? (", ") : ("), "/account": account[account.index(") : ("):]}
    wanted = [(base, "" if m[0] == "index" else m[1]) for base, body in areas.items() for m in route.findall(body)]
    admin = re.findall(r"\['([^']*)', <Admin", _between(app, "const ADMIN_ROUTES", "]\n"))
    wanted += [("/admin", p) for p in admin]
    nav = re.findall(r"\bat\('[^']*', '([^']*)'", _between(shell, "export function workspaceNav", "\n}\n"))
    pages = re.findall(r"\['([^']*)', <", _between(app, "const PAGE_ROUTES", "]\n\n"))
    wanted += [(f"/w/{WS}", p) for p in pages if f"/{p.split('/')[0]}" in nav]  # nav pages and their sub-routes
    wanted += [(f"/w/{WS}", n.strip("/")) for n in nav]
    assert len(admin) == 6 and {"index", "context-catalog/:nodeId/:tab", "settings/:tab", "*"} <= \
        {r or "index" for _, r in wanted}, "App.jsx parsed"
    assert {b for b, r in wanted if r == "*"} == {f"/w/{WS}", "/account", "/admin"}, "every area has its catch-all"
    assert {"runs", "runs/:runId", "guard", "cost", "quality", "connect"} <= {r for b, r in wanted if b == f"/w/{WS}"}

    stops = [p.values[0]["path"] for p in ACCOUNT + WORKSPACE + ADMIN]
    pats = [(b, r, _pattern(b, r)) for b, r in dict.fromkeys(wanted)]
    missing = []
    for base, r, pat in pats:
        others = [q for b2, r2, q in pats if b2 == base and r2 != r and r2 != "*"]
        # a catch-all counts only for a stop no other route of its area takes
        hit = [s for s in stops if pat.match(s) and (r != "*" or not any(q.match(s) for q in others))]
        if not hit:
            missing.append(f"{base}/{r}")
    # Tabs of the merged pages whose own reads the recorded world does not hold yet: dashboard/src/ds/hubMount.test.js renders each one and
    # asserts its page. The list is explicit and checked against that file; add a stop (with its reads in CALLS) to take a route off it.
    mount = (APP_JSX.parent / "ds" / "hubMount.test.js").read_text()
    covered = {m for m in missing if m.startswith(f"/w/{WS}/") and f"'/{m[len(f'/w/{WS}/'):]}'" in mount}
    missing = [m for m in missing if m not in covered]
    assert set(missing) == KNOWN_WITHOUT_STOP, (
        f"routes without a walkthrough stop (or a hubMount entry) that are not in KNOWN_WITHOUT_STOP: {sorted(set(missing) - KNOWN_WITHOUT_STOP)}; "
        f"listed there but now covered: {sorted(KNOWN_WITHOUT_STOP - set(missing))}")
