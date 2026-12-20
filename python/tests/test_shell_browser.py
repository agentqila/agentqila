"""Headless check of the C3 app shell. The built bundle is served through Playwright request routing (no port, no
proxy, no dashboard process); every /api call is answered here. An endpoint this file does not know answers 503
"No database", which is what a dashboard without Postgres answers, so every page is checked in a state it must
already handle."""
from __future__ import annotations

import json
import mimetypes
import time
from pathlib import Path
from urllib.parse import urlparse

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = pytest.mark.browser

STATIC = Path(__file__).resolve().parents[1] / "context_compiler" / "dashboard" / "static"
BASE = "http://cc.test"
#: Every route of App.jsx before the shell (path parameters filled in).
EXISTING = ["/", "/runs", "/runs/00000000-0000-4000-8000-000000000001", "/guard", "/traces", "/quality", "/security",
            "/budget", "/ab-tests", "/playground", "/datasets", "/debugger", "/ab-compare", "/dictionary", "/lineage",
            "/compliance", "/context-analytics", "/analytics", "/agent-run", "/handoffs", "/trace",
            "/classic/context-analytics", "/classic/agent-run", "/classic/handoffs", "/classic/trace", "/finsecops",
            "/settings", "/span/00000000-0000-4000-8000-000000000002"]
NODES = [{"id": "org_default", "kind": "org", "name": "Organization", "parent": None, "privilege": "manage"},
         {"id": "cat_fin", "kind": "catalog", "name": "Finance", "parent": "org_default", "privilege": "manage"},
         {"id": "ns_payroll", "kind": "namespace", "name": "Payroll", "parent": "cat_fin", "privilege": "manage"},
         {"id": "cat_sup", "kind": "catalog", "name": "Support", "parent": "org_default", "privilege": "manage"},
         {"id": "ns_tier1", "kind": "namespace", "name": "Tier 1", "parent": "cat_sup", "privilege": "manage"}]


class Api:
    def __init__(self, role="admin", mode="shared", org_wide=True, slow_runs=False, hold_users=False):
        self.role, self.mode, self.org_wide, self.slow_runs = role, mode, org_wide, slow_runs
        self.hold_users = hold_users  # GET /api/auth/users under the organization scope stays in flight
        self.held: list = []
        self.calls: list = []
        self.writes: list = []  # (method, path, body) of admin catalog writes

    @staticmethod
    def _json(route, body, status=200):
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body))

    def handle(self, route, request):
        path = urlparse(request.url).path
        self.calls.append((request.method, path, request.headers.get("x-cc-scope")))
        if path == "/api/auth/me":
            return self._json(route, {"authenticated": True, "username": "tester", "role": self.role})
        if path == "/api/events":
            return route.fulfill(status=200, content_type="text/event-stream", body="")
        if path == "/api/catalog/context":
            return self._json(route, {"mode": self.mode, "user": "tester", "role": self.role,
                                      "org_wide": self.org_wide, "default_scope": "org_default"})
        if path == "/api/catalog/tree":
            return self._json(route, {"mode": self.mode, "nodes": NODES})
        if path == "/api/catalog/nodes/ns_payroll":
            return self._json(route, {"node": NODES[2], "path": [{"id": n["id"], "name": n["name"], "kind": n["kind"]}
                                                                  for n in NODES[:3]],
                                      "children": [], "readable": True, "summary": {"assets": {}, "runs": 3,
                                                                                    "month_usd": 4.5, "budget_usd": None},
                                      "assets": [], "can_manage": True, "access": {"allowed": True, "reason": "ok"},
                                      "created": None, "effective": {"privilege": "manage",
                                                                     "source": {"kind": "role_admin"}, "capped": False}})
        if path.startswith("/api/catalog/nodes/") and request.method == "GET":  # the console reads every node
            node = next((n for n in NODES if path == f"/api/catalog/nodes/{n['id']}"), None)
            if node is not None and not path.endswith("/grants"):
                return self._json(route, {"node": node, "path": [], "children": [], "readable": True, "summary": None,
                                          "assets": None, "can_manage": True, "access": {"allowed": True, "reason": "ok"},
                                          "created": None, "effective": {"privilege": "manage", "source": {"kind": "role_admin"}}})
        if path == "/api/admin/catalog/grants":
            return self._json(route, {"grants": []})
        if path == "/api/runs":
            if self.slow_runs and request.headers.get("x-cc-scope") == "org_default":
                time.sleep(1.5)  # still in flight when the scope changes
            return self._json(route, {"since": "2026-10-10T00:00:00+00:00", "runs": [], "proxy_status": {}})
        if path == "/api/auth/users":
            if self.hold_users and request.headers.get("x-cc-scope") == "org_default":
                return self.held.append(route)
            return self._json(route, [{"username": "tester", "role": "admin", "active": True, "last_login": None}])
        if path.startswith("/api/admin/catalog/") and request.method in ("POST", "PUT"):
            self.writes.append((request.method, path, request.post_data))
            if path.endswith("/runs") and "refuse" in (request.post_data or ""):
                return self._json(route, {"error": "run_ids must be 1-500 run ids"}, status=400)
            return self._json(route, {"ok": True, "assigned": 2})
        if path == "/api/version":
            return self._json(route, {"api": 1, "server": {"version": "0.2.0-alpha.1", "core": "0.2.0-alpha.1",
                                                           "commit": "0123456789ab", "match": True},
                                      "proxy": None, "proxy_reachable": False, "mismatches": []})
        return self._json(route, {"error": "No database"}, status=503)


def _serve(route, request, api: Api):
    u = urlparse(request.url)
    if u.netloc != "cc.test":
        return route.abort()
    if u.path.startswith(("/api/", "/v1/")):
        return api.handle(route, request)
    f = STATIC / u.path.lstrip("/") if u.path.startswith("/assets/") else STATIC / "index.html"
    if not f.is_file():
        return route.fulfill(status=404, body="")
    ctype = "application/wasm" if f.suffix == ".wasm" else (mimetypes.guess_type(f.name)[0] or "application/octet-stream")
    return route.fulfill(status=200, body=f.read_bytes(), content_type=ctype)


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


def _open(browser, api: Api, path: str):
    page = browser.new_page()
    errors: list = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script("localStorage.setItem('cc_auth_token', 'test-token')")
    page.route("**/*", lambda route, request: _serve(route, request, api))
    page.goto(BASE + path)
    expect(page.get_by_test_id("breadcrumbs")).to_be_visible()
    return page, errors


@pytest.mark.parametrize("path", EXISTING)
def test_every_existing_route_still_renders_inside_the_shell(browser, path):
    page, errors = _open(browser, Api(), path)
    page.wait_for_timeout(300)
    assert page.get_by_text("Something went wrong").count() == 0, path
    assert errors == [], (path, errors)
    # one area is selected: the workspace dashboard, or Admin for the pages that moved under Settings
    selected = page.locator('[data-testid^="area-"][aria-selected="true"]')
    expect(selected).to_have_count(1)
    page.close()


def test_catalog_and_admin_areas_render_with_breadcrumbs(browser):
    page, errors = _open(browser, Api(), "/catalog/ns_payroll")
    expect(page.get_by_test_id("catalog-detail")).to_contain_text("Payroll")
    expect(page.get_by_test_id("breadcrumbs")).to_contain_text("Organization")
    expect(page.get_by_test_id("breadcrumbs")).to_contain_text("Finance")
    expect(page.get_by_test_id("home-runs")).to_contain_text("3")  # the level home's Runs tile (was summary-runs)
    for path, testid in (("/admin", "admin-home"), ("/account/users", "breadcrumbs"),
                         ("/admin/namespaces", "admin-namespaces"), ("/admin/grants", "admin-grants"),
                         ("/admin/budgets", "admin-budgets"), ("/admin/audit", "admin-audit")):
        page.goto(BASE + path)
        expect(page.get_by_test_id(testid)).to_be_visible()
    assert errors == []
    page.close()


def test_admin_assigns_runs_renames_a_node_and_never_saves_an_empty_budget(browser):
    api = Api()
    page, errors = _open(browser, api, "/admin/namespaces")
    page.get_by_test_id("tree-ns_payroll").click()
    page.get_by_test_id("tab-runs").click()
    form = page.get_by_test_id("assign-runs")
    form.get_by_label("Run ids").fill("11111111-1111-4111-8111-111111111111,\n22222222-2222-4222-8222-222222222222")
    form.get_by_role("button", name="Move runs here").click()
    expect(form.get_by_role("status")).to_contain_text("Moved 2")
    method, path, body = api.writes[-1]
    assert (method, path) == ("POST", "/api/admin/catalog/namespaces/ns_payroll/runs")
    assert json.loads(body)["run_ids"] == ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"]
    form.get_by_label("Run ids").fill("refuse")
    form.get_by_role("button", name="Move runs here").click()
    expect(page.get_by_role("alert")).to_contain_text("run_ids must be 1-500 run ids")
    page.get_by_test_id("tree-cat_fin").click()
    page.get_by_test_id("tab-settings").click()
    rename = page.get_by_test_id("rename-node")
    rename.get_by_label("New name").fill("Treasury")
    rename.get_by_role("button", name="Rename").click()
    page.wait_for_timeout(300)
    assert api.writes[-1][:2] == ("PUT", "/api/admin/catalog/nodes/cat_fin/name")
    assert json.loads(api.writes[-1][2]) == {"name": "Treasury"}
    page.goto(BASE + "/admin/budgets")
    before = len(api.writes)
    page.get_by_role("button", name="Save").first.click()
    expect(page.get_by_role("alert")).to_contain_text("Enter a monthly amount")
    assert len(api.writes) == before, "an empty input must not save a $0 budget"
    assert errors == []
    page.close()


def test_a_shared_user_without_org_wide_view_lands_on_runs_and_a_foreign_remembered_scope_resets(browser):
    api = Api(role="viewer", org_wide=False)
    page = browser.new_page()
    page.add_init_script("localStorage.setItem('cc_auth_token', 'test-token'); localStorage.setItem('cc_scope', 'cat_gone')")
    page.route("**/*", lambda route, request: _serve(route, request, api))
    page.goto(BASE + "/")
    expect(page.get_by_test_id("breadcrumbs")).to_contain_text("Runs")
    expect(page.get_by_test_id("scope-indicator")).to_have_text("Organization")
    assert page.evaluate("localStorage.getItem('cc_scope')") == "org_default"
    page.close()


def test_admin_is_hidden_and_refused_for_other_roles_and_org_wide_pages_are_disabled(browser):
    page, _ = _open(browser, Api(role="viewer", org_wide=False), "/runs")
    assert page.get_by_test_id("area-admin").count() == 0
    # the consolidated sidebar: the org-wide pages are disabled with their reason; Runs and Safety (Approvals) stay open
    for label in ("Overview", "Cost and savings", "Quality", "Incidents", "Offline evaluation"):
        expect(page.locator('[aria-disabled="true"]', has_text=label).first).to_be_visible()
    for key in ("runs", "guard", "connect", "debug", "context-catalog"):  # Runs, Safety, Connect, Debug and the catalog stay open
        expect(page.get_by_test_id(f"nav-{key}")).to_have_count(1)
        expect(page.get_by_test_id(f"nav-{key}")).not_to_have_attribute("aria-disabled", "true")
    # a disabled row is focusable and says why in its accessible description, not only on hover
    disabled = page.locator('[aria-disabled="true"]', has_text="Cost and savings")
    expect(disabled).to_have_attribute("tabindex", "0")
    expect(disabled).to_contain_text("Organization-wide view: ask an admin")
    page.goto(BASE + "/admin/grants")
    expect(page.get_by_test_id("admin-refused")).to_be_visible()
    page.close()


def test_the_sidebar_lists_the_eight_pages_and_the_old_addresses_still_work(browser):
    page, _ = _open(browser, Api(mode="local"), "/runs")
    links = page.locator("nav a[data-testid^='nav-']")
    # the consolidated sidebar (shell.js workspaceNav): Overview, Connect, Runs, Incidents, Quality, Offline evaluation, Safety,
    # Cost and savings, Audit, Coverage, Debug, Context catalog, Control tower and Settings
    expect(links).to_have_count(14)
    for testid in ("overview", "runs", "cost", "guard", "quality", "incidents", "connect", "debug", "settings", "offline-eval",
                   "context-catalog", "control-tower", "settings-audit", "governance-coverage"):
        expect(page.get_by_test_id(f"nav-{testid}")).to_be_visible()
    for old in ("Anomalies", "Evaluation", "Compression", "Reliability", "Insights", "FinSecOps", "Playground", "Change log"):
        expect(page.get_by_role("link", name=old, exact=True)).to_have_count(0)
    # an old address redirects to its tab, keeping the query
    page.goto(BASE + "/budget?x=1")
    expect(page).to_have_url(BASE + "/cost/limits?x=1")
    page.goto(BASE + "/anomalies")
    expect(page).to_have_url(BASE + "/incidents/feed")
    page.goto(BASE + "/approvals")
    expect(page).to_have_url(BASE + "/guard/approvals")
    page.close()


def test_local_mode_shows_one_namespace_and_no_selector(browser):
    page, _ = _open(browser, Api(mode="local"), "/runs")
    expect(page.get_by_test_id("scope-indicator")).to_have_text("Local · one namespace")
    assert page.get_by_test_id("scope-selector").count() == 0
    page.close()


def test_changing_scope_aborts_the_request_in_flight_and_reloads_under_the_new_scope(browser):
    api = Api(slow_runs=True)
    page, errors = _open(browser, api, "/runs")
    for _ in range(100):  # the first Runs read is in flight (slow) before the scope changes
        if any(p == "/api/runs" for m, p, scope in api.calls):
            break
        page.wait_for_timeout(100)
    page.get_by_test_id("scope-selector").select_option("cat_fin")
    expect(page.get_by_test_id("scope-indicator")).to_have_text("Organization / Finance")
    page.wait_for_timeout(2000)
    runs = [scope for m, p, scope in api.calls if p == "/api/runs"]
    assert runs[0] == "org_default" and runs[-1] == "cat_fin", runs
    assert page.evaluate("localStorage.getItem('cc_scope')") == "cat_fin"
    assert errors == []
    page.close()


def test_a_request_ended_by_a_scope_change_shows_no_error(browser):
    """The scope changes while a request is in flight: it is aborted, and the page shows no error for it."""
    api = Api(slow_runs=True)
    page, errors = _open(browser, api, "/runs")
    page.get_by_test_id("scope-selector").select_option("cat_fin")
    expect(page.get_by_test_id("scope-indicator")).to_have_text("Organization / Finance")
    page.wait_for_timeout(2500)  # the answer to the aborted request would be an error: it must never render
    texts = " ".join(page.get_by_role("alert").all_inner_texts()).lower()  # other mocked-away reads may show their own notes
    assert "abort" not in texts and "cancel" not in texts, texts
    assert page.get_by_text("stale answer").count() == 0
    assert errors == []
    page.close()
