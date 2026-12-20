"""Browser walkthrough of workspaces (C3 R2 slice 1, spec 1, 7 and 11): local mode is unchanged, legacy URLs land on
their /w/ form in shared mode, switching workspace aborts what is in flight, the Account console creates a workspace
and adds a member, and a new member goes from "added to the workspace" to a copied client snippet in the tokens page.

The bundle is served through Playwright request routing, as in test_shell_browser.py; every /api call the workspace
pages make (dashboard/src/workspaceApi.js) is answered by WsApi below with the shapes of spec 7.2."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from urllib.parse import urlparse

import pytest

from test_shell_browser import BASE, EXISTING, STATIC, Api, _serve

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = pytest.mark.browser

PROXY_URL = "http://cc.internal:8760"
NEW_ID, OLD_ID = "3f9a1c2d4e5b6a70", "91b0e7c35a2d4f18"  # token ids as workspace_api.TOKEN_ID accepts them
TOKEN = f"ccwt_{NEW_ID}_" + "Qx7-" * 10 + "abc"  # 16 hex id, 43 base64url secret
assert len(TOKEN.split("_")[2]) == 43
PROVIDER_KEY = re.compile(r"sk-|ANTHROPIC_AUTH_TOKEN")
RUN_ID = "00000000-0000-4000-8000-000000000001"
SOON = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 5 * 86400))
NAMES = {"ws_fin": "Finance", "ws_default": "Default"}
#: Recorded copies: the dashboard is served from a plain-http origin, so CopyField falls back to execCommand('copy').
COPY_HOOK = """
window.__copied = [];
const _exec = document.execCommand.bind(document);
document.execCommand = (cmd, ...rest) => {
  if (cmd !== 'copy') return _exec(cmd, ...rest);
  const ta = document.querySelector('body > textarea[readonly]');
  window.__copied.push(ta ? ta.value : null);
  return true;
};
"""


class WsApi(Api):
    """The shell's mocked API plus the workspace (member) routes and the Account console, with the response shapes
    of python/context_compiler/workspace_api.py."""

    def __init__(self, tokens=None, hold_run_pages=False, **kw):
        super().__init__(**kw)
        self.headers: list = []  # (path, X-CC-Workspace) of every /api call
        self.writes: list = []  # (method, path, body) of every non-GET /api call
        self.held: list = []
        self.hold_run_pages = hold_run_pages  # /api/runs/<id>... under ws_fin stays in flight
        self.revoke_pending = 0
        self.tokens = list(tokens or [])

    def handle(self, route, request):
        path = urlparse(request.url).path
        ws_header = request.headers.get("x-cc-workspace")
        self.headers.append((path, ws_header))
        if request.method != "GET":
            self.writes.append((request.method, path, json.loads(request.post_data) if request.post_data else None))
        j = self._json
        if self.hold_run_pages and path.startswith("/api/runs/") and ws_header == "ws_fin":
            return self.held.append(route)
        if path == "/api/workspaces":
            return j(route, {"workspaces": [{"id": "ws_fin", "name": "Finance", "ws_role": "admin"},
                                            {"id": "ws_default", "name": "Default", "ws_role": "user"}]})
        if path.startswith("/api/w/"):
            parts = path.split("/", 4)
            ws, rest = parts[3], (parts[4] if len(parts) > 4 else "")
            if ws not in NAMES:
                return j(route, {"error": "workspace_not_found"}, 404)
            if rest == "summary":
                return j(route, {"id": ws, "name": NAMES[ws], "description": "", "my_role": "admin", "status": "active",
                                 "bindings": [{"catalog": "cat_fin", "name": "Finance", "access": "read_write"}],
                                 "runs_schema_id": "ns_payroll", "proxy_public_url": PROXY_URL,
                                 "token_default_days": 90, "token_max_days": 365})
            if rest == "members":
                return j(route, {"members": [{"principal_id": "tester", "kind": "user", "display_name": "tester",
                                              "status": "active", "ws_role": "admin", "via": None}]})
            if rest.startswith("members/") and request.method == "PUT":
                return j(route, {"ok": True})
            if rest in ("tokens", "tokens/all") and request.method == "GET":
                return j(route, {"tokens": self.tokens})
            if rest == "tokens" and request.method == "POST":
                body = json.loads(request.post_data)
                self.tokens.append(_token_row(NEW_ID, body["name"], TOKEN[:21], "2026-10-18T00:00:00Z",
                                              "2027-01-16T00:00:00Z", ws))
                return j(route, {"token": TOKEN, "token_id": NEW_ID, "prefix": TOKEN[:21],
                                 "expires_at": "2027-01-16T00:00:00Z", "snippets_base_url": PROXY_URL})
            if rest.startswith("tokens/") and request.method == "DELETE":
                tid = rest.split("/", 1)[1]
                for t in self.tokens:
                    if t["token_id"] == tid:
                        t.update(revoked_at="2026-10-18T01:00:00Z", revoked_by="tester", status="revoked")
                return j(route, {"ok": True, "replicas": {"acked": 2 - self.revoke_pending, "pending": self.revoke_pending}})
        if path == "/api/account/workspaces":
            if request.method == "POST":
                return j(route, {"ok": True, "id": "ws_treasury"})
            return j(route, {"workspaces": [{"id": "ws_fin", "name": "Finance", "description": "", "status": "active",
                                             "runs_schema_id": "ns_payroll", "members": 1, "tokens": 0,
                                             "runs_30d": 3}]})
        if path.startswith("/api/account/workspaces/"):
            wid = path.split("/")[4]
            return j(route, {"id": wid, "name": NAMES.get(wid, "Treasury"), "description": "", "status": "active",
                             "runs_schema_id": "ns_payroll", "created_at": "2026-10-18T00:00:00+00:00",
                             "created_by": "tester", "proxy_public_url": PROXY_URL,
                             "bindings": [{"catalog": "cat_fin", "name": "Finance", "access": "read_write"}],
                             "members": 1, "tokens": 0, "runs_30d": 3})
        if path == "/api/account/principals":
            return j(route, {"principals": [
                {"id": "alice", "kind": "user", "name": "alice", "status": "active", "created_at": "2026-10-18T00:00:00"},
                {"id": "tester", "kind": "user", "name": "tester", "status": "active",
                 "created_at": "2026-10-18T00:00:00"}]})
        if path == "/api/account/settings":
            return j(route, {"unattributed_requests": "refuse", "allow_client_provider_keys": False,
                             "token_default_days": 90, "token_max_days": 365, "proxy_public_url": PROXY_URL})
        return super().handle(route, request)


def _token_row(token_id, name, prefix, created_at, expires_at, ws="ws_fin"):
    """A row as workspace_api._token_row answers it (status as list_tokens computes it)."""
    return {"token_id": token_id, "name": name, "prefix": prefix, "created_at": created_at, "last_used_at": None,
            "expires_at": expires_at, "revoked_at": None, "principal_id": "tester", "workspace_id": ws,
            "status": "active", "created_by": "tester", "revoked_by": None}


def _until(page, cond, what: str, timeout_s: float = 5.0):
    """Poll `cond()` (letting the page run between checks) until it is true or the deadline passes."""
    deadline = time.monotonic() + timeout_s
    while not cond():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        page.wait_for_timeout(25)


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


def _open(browser, api: WsApi, path: str, remembered: str | None = None):
    page = browser.new_page()
    errors: list = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    init = "localStorage.setItem('cc_auth_token', 'test-token');"
    if remembered:
        init += f"localStorage.setItem('cc_workspace', '{remembered}');"
    page.add_init_script(init + COPY_HOOK)
    page.route("**/*", lambda route, request: _serve(route, request, api))
    page.goto(BASE + path)
    expect(page.get_by_test_id("breadcrumbs")).to_be_visible()
    return page, errors


def _hrefs(page) -> list:
    return page.eval_on_selector_all("a[href]", "els => els.map(e => e.getAttribute('href'))")


# ---- local mode: nothing changes for the single user ----

#: R1 routes that already redirected before workspaces (components/LegacyRedirect.jsx, unchanged): they still land
#: where they did; every other route stays at its own URL.
R1_REDIRECTS = {"/context-analytics": "/runs", "/agent-run": "/runs", "/handoffs": "/runs", "/trace": "/"}

#: Old addresses that now redirect to a tab of a merged page (dashboard/src/ds/routeAliases.js, page consolidation): they land on the
#: tab, query kept. Read from the table itself so the two cannot drift.
_ALIASES = Path(__file__).resolve().parents[2] / "dashboard" / "src" / "ds" / "routeAliases.js"
ALIAS_LANDS = {old: new for old, new in re.findall(r"\['(/[\w-]+)', '(/[\w/-]*)', '[\w]*'\]", _ALIASES.read_text(encoding="utf-8"))}
assert len(ALIAS_LANDS) == 25 and ALIAS_LANDS["/budget"] == "/cost/limits"
LANDS = {**ALIAS_LANDS, **R1_REDIRECTS}


@pytest.mark.parametrize("path", EXISTING)
def test_local_mode_renders_every_existing_route_at_its_url_without_a_switcher(browser, path):
    api = WsApi(mode="local")
    page, errors = _open(browser, api, path)
    page.wait_for_load_state("networkidle")  # the page has made and settled its calls
    assert urlparse(page.url).path == LANDS.get(path, path)
    assert page.get_by_text("Something went wrong").count() == 0, path
    assert page.get_by_test_id("workspace-switcher").count() == 0
    assert [h for h in _hrefs(page) if "/w/" in h] == []
    assert [p for p, h in api.headers if h is not None] == [], "local requests never carry X-CC-Workspace"
    assert errors == [], (path, errors)
    page.close()


# ---- shared mode: legacy URLs land on their workspace form ----

def test_the_workspace_sidebar_is_the_eight_pages_and_a_collapsible_workspace_group(browser):
    page, errors = _open(browser, WsApi(), "/w/ws_fin/runs")
    for label in ("Overview", "Runs", "Cost and savings", "Safety", "Quality", "Incidents", "Connect", "Debug setup", "Settings"):
        expect(page.get_by_role("link", name=label, exact=True)).to_have_count(1)
    toggle = page.get_by_test_id("nav-group-toggle")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(page.get_by_role("link", name="Explore", exact=True)).to_have_count(0)
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(toggle).to_have_attribute("aria-controls", "nav-group-workspace")
    for label in ("Explore", "Tools", "Agents", "Projects"):
        expect(page.get_by_role("link", name=label, exact=True)).to_have_count(1)
    # the user's choice wins: collapsing while on one of the group's pages sticks (the toggle is never dead)
    page.get_by_role("link", name="Explore", exact=True).click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(page.get_by_role("link", name="Projects", exact=True)).to_have_count(0)
    for old in ("Anomalies", "Evaluation", "Compression", "Insights", "Playground"):
        expect(page.get_by_role("link", name=old, exact=True)).to_have_count(0)
    assert errors == []
    page.close()


def test_an_old_address_in_a_workspace_lands_on_its_tab_keeping_query_and_hash(browser):
    page, errors = _open(browser, WsApi(), "/w/ws_fin/budget?x=1#top")
    expect(page).to_have_url(BASE + "/w/ws_fin/cost/limits?x=1#top")
    assert errors == []
    page.close()


def test_a_legacy_url_lands_on_the_first_workspace_keeping_query_and_hash(browser):
    api = WsApi()
    page, errors = _open(browser, api, "/runs?status=ok#top")
    expect(page).to_have_url(BASE + "/w/ws_fin/runs?status=ok#top")
    expect(page.get_by_test_id("workspace-switcher")).to_contain_text("Finance")
    _until(page, lambda: any(p == "/api/runs" for p, _ in api.headers), "the Runs call")
    assert [h for p, h in api.headers if p == "/api/runs"][-1] == "ws_fin"
    assert page.evaluate("localStorage.getItem('cc_workspace')") == "ws_fin"
    assert errors == []
    page.close()


def test_a_legacy_url_lands_on_the_remembered_workspace(browser):
    page, errors = _open(browser, WsApi(), "/guard?x=1#h", remembered="ws_default")
    expect(page).to_have_url(BASE + "/w/ws_default/guard?x=1#h")
    assert errors == []
    page.close()


def test_a_legacy_catalog_url_maps_to_explore(browser):
    page, errors = _open(browser, WsApi(), "/catalog/ns_payroll")
    expect(page).to_have_url(BASE + "/w/ws_fin/explore/ns_payroll")
    expect(page.get_by_test_id("catalog-detail")).to_contain_text("Payroll")
    assert errors == []
    page.close()


# ---- switching workspace ----

def test_switching_from_a_run_page_goes_to_runs_and_aborts_what_is_in_flight(browser):
    api = WsApi(hold_run_pages=True)
    page, errors = _open(browser, api, f"/w/ws_fin/runs/{RUN_ID}")
    failed: list = []
    page.on("requestfailed", lambda r: failed.append((urlparse(r.url).path, r.failure)))
    _until(page, lambda: len(api.held) > 0, "the run page's requests to be in flight")
    held = {urlparse(r.request.url).path for r in api.held}
    page.get_by_test_id("workspace-switcher").click()
    page.get_by_test_id("switch-ws_default").click()
    expect(page).to_have_url(BASE + "/w/ws_default/runs")

    def aborted():
        return {p for p, why in failed if why and "ABORTED" in why.upper()}
    _until(page, lambda: held <= aborted(), f"{held} to be aborted (failed: {failed})")
    _until(page, lambda: any(p == "/api/runs" and h == "ws_default" for p, h in api.headers),
           "the Runs call under ws_default")
    assert [h for p, h in api.headers if p == "/api/runs"][-1] == "ws_default"
    assert page.evaluate("localStorage.getItem('cc_workspace')") == "ws_default"
    assert errors == []
    page.close()


# ---- Account console ----

def _field(dialog, label: str):
    return dialog.locator("div.grid").filter(has_text=re.compile("^" + re.escape(label)))


def test_account_console_creates_a_workspace_and_adds_a_member(browser):
    api = WsApi()
    page, errors = _open(browser, api, "/account/workspaces")
    page.get_by_role("button", name="+ Create workspace").click()
    dlg = page.get_by_test_id("create-dialog")
    dlg.get_by_label("Name").fill("Treasury")
    dlg.get_by_label("Description").fill("Cash and payments")
    _field(dlg, "Bind read/write").get_by_label("Finance").check()
    dlg.get_by_label("Runs land in").select_option("ns_payroll")
    _field(dlg, "Members").get_by_label("alice").check()
    _field(dlg, "Workspace admins").get_by_label("tester").check()
    dlg.get_by_role("button", name="Create").click()
    expect(page).to_have_url(BASE + "/account/workspaces/ws_treasury")
    created = [b for m, p, b in api.writes if (m, p) == ("POST", "/api/account/workspaces")]
    assert created == [{"name": "Treasury", "description": "Cash and payments",
                        "bindings": [{"catalog": "cat_fin", "access": "read_write"}], "runs_schema_id": "ns_payroll",
                        "members": ["alice"], "admins": ["tester"], "grant_runs_read": True}]

    page.goto(BASE + "/account/workspaces/ws_fin/members")
    page.get_by_role("button", name="+ Add member").click()
    dlg = page.get_by_test_id("create-dialog")
    dlg.get_by_label("User or group").select_option("alice")
    dlg.get_by_label("Role").select_option("admin")
    dlg.get_by_role("button", name="Add").click()
    expect(page.get_by_test_id("action-status")).to_have_text("Member added")
    assert api.writes[-1] == ("PUT", "/api/w/ws_fin/members/alice", {"ws_role": "admin"})
    assert all(h is None for p, h in api.headers if p.startswith("/api/account/")), "account calls carry no workspace"
    assert errors == []
    page.close()


# ---- workspace Settings -> Tokens: from "added to the workspace" to a copied snippet ----

def test_a_new_member_creates_a_token_copies_a_snippet_and_revokes_it(browser):
    expiring = _token_row(OLD_ID, "ci-bot", f"ccwt_{OLD_ID}", "2026-07-21T00:00:00Z", SOON)
    api = WsApi(tokens=[])
    page, errors = _open(browser, api, "/w/ws_fin/settings/tokens")
    expect(page.get_by_test_id("tokens-panel")).to_contain_text("No tokens yet")

    # Spec 1: create a token, copy one snippet, run the client (outside the browser) = 3 steps. The interactions below
    # are the whole browser part: step 1 is the create dialog (open, name, Create), step 2 is one Copy click; the
    # lifetime, the snippet tab and "Show token" are never touched, and the clipboard then holds a working snippet.
    page.get_by_role("button", name="+ Create token").first.click()
    page.get_by_test_id("create-dialog").get_by_label("Name").fill("laptop")
    page.get_by_test_id("create-dialog").get_by_role("button", name="Create").click()
    new = page.get_by_test_id("new-token")
    expect(new).to_contain_text("copy it now, it is not shown again")
    new.get_by_test_id("snippet").get_by_role("button", name="Copy").click()
    expect(new.get_by_test_id("snippet").get_by_role("button", name="Copied")).to_be_visible()
    copied = page.evaluate("window.__copied")
    assert copied == [json.dumps({"env": {"ANTHROPIC_BASE_URL": PROXY_URL, "ANTHROPIC_API_KEY": TOKEN}})]
    assert not PROVIDER_KEY.search(copied[0].replace(TOKEN, ""))
    create = [b for m, p, b in api.writes if (m, p) == ("POST", "/api/w/ws_fin/tokens")]
    assert create == [{"name": "laptop", "expires_days": 90}]

    # The token is masked until shown; every snippet carries the base URL and the token and no provider key.
    shown = new.get_by_test_id("new-token-value").get_by_test_id("copy-value").input_value()
    assert TOKEN not in shown and shown.startswith(TOKEN[:22])
    new.get_by_role("button", name="Show token").click()
    expected = {
        "claude-code": f'{{"env": {{"ANTHROPIC_BASE_URL": "{PROXY_URL}", "ANTHROPIC_API_KEY": "{TOKEN}"}}}}',
        "claude-code-subscription": f'{{"env": {{"ANTHROPIC_BASE_URL": "{PROXY_URL}", '
                                    f'"ANTHROPIC_CUSTOM_HEADERS": "X-CC-Token: {TOKEN}"}}}}',
        "python": f'client = anthropic.Anthropic(base_url="{PROXY_URL}", api_key="{TOKEN}")',
        "node": f'const client = new Anthropic({{ baseURL: "{PROXY_URL}", apiKey: "{TOKEN}" }})',
    }
    for sid, text in expected.items():
        new.get_by_test_id(f"snippet-{sid}").click()
        snippet = new.get_by_test_id("snippet")
        expect(snippet.get_by_test_id("copy-value")).to_have_text(text)
        rendered = snippet.get_by_test_id("copy-value").inner_text()
        assert not PROVIDER_KEY.search(rendered.replace(TOKEN, "")), sid
        snippet.get_by_role("button", name="Copy").click()
        _until(page, lambda: len(page.evaluate("window.__copied")) > 0
               and page.evaluate("window.__copied")[-1] == text, f"the {sid} snippet to be copied")
        assert not PROVIDER_KEY.search(page.evaluate("window.__copied")[-1].replace(TOKEN, "")), sid

    # Shown once: gone after navigating away and back; the list shows only its prefix.
    page.get_by_test_id("tab-members").click()
    expect(page.get_by_test_id("members-panel")).to_be_visible()
    page.get_by_test_id("tab-tokens").click()
    expect(page.get_by_test_id("tokens-table")).to_contain_text("laptop")
    assert page.get_by_test_id("new-token").count() == 0
    assert TOKEN not in page.content()

    # Revoke: acknowledged by every proxy, then a case still pending on one.
    api.tokens.append(expiring)
    page.reload()
    table = page.get_by_test_id("tokens-table")
    table.locator("tr", has_text="laptop").get_by_role("button", name="Revoke").click()
    page.get_by_test_id("confirm-dialog").get_by_role("button", name="Revoke").click()
    expect(page.get_by_test_id("action-status")).to_have_text("Revoked on all proxies")
    assert api.writes[-1] == ("DELETE", f"/api/w/ws_fin/tokens/{NEW_ID}", None)
    api.revoke_pending = 1
    table.locator("tr", has_text="ci-bot").get_by_role("button", name="Revoke").click()
    page.get_by_test_id("confirm-dialog").get_by_role("button", name="Revoke").click()
    expect(page.get_by_test_id("action-status")).to_have_text("Pending on 1 proxy…")
    assert api.writes[-1] == ("DELETE", f"/api/w/ws_fin/tokens/{OLD_ID}", None)

    token_calls = [h for p, h in api.headers if p.startswith("/api/w/ws_fin/")]
    assert token_calls and all(h == "ws_fin" for h in token_calls)
    assert errors == []
    page.close()
