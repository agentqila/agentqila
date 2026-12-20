"""Browser walkthrough of org cost and budgets (C3 R2 slice 4, plan Task 11; spec 7.3): in shared mode Account › Cost
shows three workspaces with their budget badges, the Budgets tab sets Support's budget (warn, then block with the
consequence and the overshoot bound in the dialog) and saves it, Support's cost detail shows principals, models and
daily spend, a member's workspace Overview shows the Budget tile (amber at warning, red when blocked) and the Settings
tab shows the fail switch with its line. In local mode /account/cost renders "Available in shared mode", there is no
Cost item and no Budget tile.

The bundle is served through Playwright request routing, as in test_workspace_browser.py; every cost and budget call
(dashboard/src/workspaceApi.js) is answered by CostApi below with the shapes of python/context_compiler/cost_api.py.
Every figure and status is the mocked server's: the page only formats them."""
from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest
from test_shell_browser import BASE, Api
from test_workspace_browser import (  # noqa: F401 - the module's browser fixture
    _open,
    browser,
)

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = pytest.mark.browser

M = 1_000_000
RESETS = 1793491200  # 2026-11-01T00:00:00Z
NAMES = {"ws_fin": "Finance", "ws_sup": "Support", "ws_res": "Research", "ws_old": "Legacy"}
#: The page's own lines (dashboard/src/ds/cost.js), checked verbatim.
WARN_LINE = "Warns at 80% of the limit and again at the limit; requests are never refused."
BLOCK_LINE = ("Warns at 80% of the limit; at the limit every request is refused (400 budget_exhausted) until the "
              "period resets.")
BOUND_LINE = ("A blocking budget can be overshot by the cost of requests already in flight plus the other proxy "
              "replicas' traffic since their last flush: about 2 s of it on a fast database, and more for a replica "
              "whose flushes keep failing.")
FAIL_OPEN_LINE = ("When spend counters are out of date or the budget engine fails, requests are forwarded and recorded "
                  "(fail open). A workspace already seen at its blocking limit this period is refused in either mode.")


def _status(ws, reason, action, spent, limit, enforce, pct):
    """budget.rs' status JSON (budgets.status_of) for a workspace with a budget."""
    return {"action": action, "reason": reason, "workspace": ws, "period": "2026-10", "spent_micros": spent,
            "limit_micros": limit, "pct": pct, "resets_at_s": RESETS, "stale_s": None, "first": False,
            "forecast_micros": spent * 2, "unpriced_requests": 0, "unflushed_micros": 0, "enforce": enforce,
            "warn_pct": 80}


def _budget(ws, limit_usd, enforce, status):
    return {"limit_usd": limit_usd, "warn_pct": 80, "enforce": enforce, "period": "month",
            "updated_at": "2026-10-18T09:00:00+00:00", "updated_by": "tester", "status": status}


def _figures(spend, requests, cache, compression):
    return {"spend_usd": spend / M, "spend_micros": spend, "requests": requests, "cache_savings_usd": cache / M,
            "compression_savings_usd": compression / M, "unpriced_requests": 0, "approximate": False}


FIN = _status("ws_fin", "within", "allow", 402_100_000, 1_000_000_000, "warn", 40.21)
SUP_BLOCKED = _status("ws_sup", "budget_exhausted", "block", 50_030_000, 50_000_000, "block", 100.06)
SUP_WARNING = _status("ws_sup", "budget_warning", "warn", 41_000_000, 50_000_000, "block", 82.0)
NO_BUDGET = {"action": "allow", "reason": "no_budget", "workspace": "ws_sup", "period": "2026-10",
             "spent_micros": 0, "limit_micros": 0, "pct": 0, "resets_at_s": RESETS, "stale_s": None, "first": False,
             "forecast_micros": 0, "unpriced_requests": 0, "unflushed_micros": 0, "enforce": None, "warn_pct": None}


class CostApi(Api):
    """The shell's mocked API plus the workspace pages a member opens and the slice 4 cost routes."""

    def __init__(self, member_of=("ws_sup",), **kw):
        super().__init__(**kw)
        self.member_of = list(member_of)
        self.paths: list = []  # every /api path called
        self.writes: list = []  # (method, path, body) of every non-GET /api call
        self.tile = SUP_WARNING  # Support's status as GET /api/w/ws_sup/budget answers it
        self.detail_fails: list = []  # HTTP statuses the next GET /api/account/cost/ws_sup calls answer, in order
        self.budgets = [  # GET /api/account/budgets rows (Support is added by the PUT)
            {"workspace_id": "ws_fin", "name": "Finance", "workspace_status": "active", "limit_usd": "1000.00",
             "warn_pct": 80, "enforce": "warn", "period": "month", "updated_at": "2026-10-18T09:00:00+00:00",
             "updated_by": "tester", "budget_status": FIN},
            {"workspace_id": "ws_old", "name": "Legacy", "workspace_status": "archived", "limit_usd": "20.00",
             "warn_pct": 80, "enforce": "warn", "period": "month", "updated_at": "2026-09-02T09:00:00+00:00",
             "updated_by": "tester", "budget_status": _status("ws_old", "within", "allow", 0, 20 * M, "warn", 0.0)},
        ]

    def handle(self, route, request):
        u = urlparse(request.url)
        path, query = u.path, parse_qs(u.query)
        self.paths.append(path)
        if request.method != "GET":
            self.writes.append((request.method, path, json.loads(request.post_data) if request.post_data else None))
        j = self._json
        if path == "/api/workspaces":
            return j(route, {"workspaces": [{"id": w, "name": NAMES[w], "ws_role": "user"} for w in self.member_of]})
        if path.startswith("/api/w/"):
            ws, _, rest = path[len("/api/w/"):].partition("/")
            if ws not in self.member_of and self.role != "admin":
                return j(route, {"error": "workspace_not_found"}, 404)
            if rest == "summary":
                return j(route, {"id": ws, "name": NAMES[ws], "description": "", "my_role": "user",
                                 "status": "active", "bindings": [], "runs_schema_id": None,
                                 "proxy_public_url": None, "token_default_days": 90, "token_max_days": 365})
            if rest in ("tokens", "tokens/all"):
                return j(route, {"tokens": []})
            if rest == "budget":
                st = self.tile
                none = st["reason"] == "no_budget"
                return j(route, {"workspace_id": ws, "name": NAMES[ws], "period": "2026-10",
                                 "period_start": "2026-10-01T00:00:00+00:00",
                                 **_figures(st["spent_micros"], 1200, 3_100_000, 410_000),
                                 "spent_micros": st["spent_micros"],
                                 "limit_micros": None if none else st["limit_micros"],
                                 "pct": None if none else st["pct"], "forecast_micros": st["forecast_micros"],
                                 "resets_at_s": RESETS, "enforce": st["enforce"], "warn_pct": st["warn_pct"],
                                 "limit_usd": None if none else "50.00", "status": st})
        if path == "/api/account/cost":
            assert query.get("window", ["period"]) == ["period"], query
            return j(route, self.org_cost())
        if path == "/api/account/cost/ws_sup":
            if self.detail_fails:
                code = self.detail_fails.pop(0)
                return j(route, {"error": "workspace_not_found" if code == 404 else "unavailable"}, code)
            return j(route, self.support_cost())
        if path == "/api/account/budgets":
            return j(route, {"period": "2026-10", "cost_rules_fail": "open", "budgets": self.budgets})
        if path.startswith("/api/account/budgets/") and request.method == "PUT":
            ws, body = path.rsplit("/", 1)[1], json.loads(request.post_data)
            row = {"workspace_id": ws, "name": NAMES[ws], "workspace_status": "active",
                   "limit_usd": f"{float(body['limit_usd']):.2f}", "warn_pct": body["warn_pct"],
                   "enforce": body["enforce"], "period": "month", "updated_at": "2026-10-19T10:00:00+00:00",
                   "updated_by": "tester",
                   "budget_status": _status(ws, "within", "allow", 0, int(body["limit_usd"]) * M, body["enforce"], 0)}
            self.budgets = [b for b in self.budgets if b["workspace_id"] != ws] + [row]
            stored = {k: v for k, v in row.items() if k not in ("budget_status", "workspace_status")}
            return j(route, {**stored, "status": "active", "applies_within_s": 2})
        if path == "/api/account/workspaces":
            return j(route, {"workspaces": [{"id": w, "name": n, "description": "",
                                             "status": "archived" if w == "ws_old" else "active", "members": 1,
                                             "tokens": 0, "runs_30d": 3} for w, n in NAMES.items()]})
        if path == "/api/account/cost-settings":
            return j(route, {"cost_rules_fail": "open", "updated_at": "2026-10-18T09:00:00+00:00",
                             "updated_by": "system"})
        return super().handle(route, request)

    @staticmethod
    def org_cost():
        def row(ws, spend, budget, blocked=0, warned=0):
            return {"workspace_id": ws, "name": NAMES[ws], **_figures(spend, 900, 1_410_000_000, 30_020_000),
                    "forecast_micros": spend * 2, "period_spend_micros": spend, "warned": warned,
                    "blocked": blocked, "budget": budget,
                    "daily": [{"day": "2026-10-18", "spend_usd": spend / 2 / M, "requests": 450,
                               "cache_savings_usd": 0.0},
                              {"day": "2026-10-19", "spend_usd": spend / 2 / M, "requests": 450,
                               "cache_savings_usd": 0.0}]}
        return {"window": "period", "since": "2026-10-01T00:00:00+00:00", "period": "2026-10",
                "period_start": "2026-10-01T00:00:00+00:00", "cost_rules_fail": "open",
                "workspaces": [row("ws_fin", 402_100_000, _budget("ws_fin", "1000.00", "warn", FIN)),
                               row("ws_sup", 50_030_000, _budget("ws_sup", "50.00", "block", SUP_BLOCKED), 37, 4),
                               row("ws_res", 360_270_000, None)],
                "unattributed": {**_figures(0, 0, 0, 0), "daily": []},
                # forecast: the server's sum of every workspace's forecast_of (cost_api.org_cost)
                "totals": {**_figures(812_400_000, 2700, 4_230_000_000, 90_060_000),
                           "forecast_micros": 1_624_800_000, "forecast_usd": 1624.8}}

    @staticmethod
    def support_cost():
        def fig(spend, requests):
            f = _figures(spend, requests, 10_000_000, 0)
            f.pop("compression_savings_usd")
            return f
        return {"workspace_id": "ws_sup", "name": "Support", "status": "active", "window": "period",
                "since": "2026-10-01T00:00:00+00:00", "period": "2026-10",
                "period_start": "2026-10-01T00:00:00+00:00", **_figures(50_030_000, 900, 210_000_000, 4_110_000),
                "forecast_micros": 100_060_000, "period_spend_micros": 50_030_000, "warned": 4, "blocked": 37,
                "budget": _budget("ws_sup", "50.00", "block", SUP_BLOCKED),
                "principals": [{"principal_id": "dana", **fig(30_000_000, 500)},
                               {"principal_id": "erin", **fig(20_030_000, 400)}],
                "models": [{"model": "claude-sonnet-4-5", **fig(50_030_000, 900)}],
                "daily": [{"day": "2026-10-18", "spend_usd": 25.0, "requests": 450, "cache_savings_usd": 5.0},
                          {"day": "2026-10-19", "spend_usd": 25.03, "requests": 450, "cache_savings_usd": 5.0}],
                "reconciliation": {"period": "2026-10", "ledger_usd": 50.03, "ledger_micros": 50_030_000,
                                   "ledger_requests": 900, "replicas": 2, "usage_usd": 50.03,
                                   "usage_micros": 50_030_000, "diff_pct": 0.0}}


def _row(page, table: str, text: str):
    return page.get_by_test_id(table).locator("tr", has_text=text)


# ---- shared mode: the org admin's Account › Cost ----

def test_overview_shows_three_workspaces_with_their_badges(browser):  # noqa: F811
    api = CostApi()
    page, errors = _open(browser, api, "/account/cost")
    table = page.get_by_test_id("cost-table")
    expect(table).to_contain_text("Research")
    expect(page.get_by_role("tab", name="Overview")).to_have_attribute("aria-selected", "true")
    expect(page.locator('nav a[href="/account/cost"], aside a[href="/account/cost"]').first).to_be_visible()  # nav item
    for name, status, used in (("Finance", "ok", "40%"), ("Support", "blocked", "100%")):
        bar = _row(page, "cost-table", name).get_by_test_id("used-bar")
        expect(bar).to_have_attribute("data-status", status)
        expect(bar).to_contain_text(used)
    expect(_row(page, "cost-table", "Research")).to_contain_text("no budget")
    expect(_row(page, "cost-table", "Support")).to_contain_text("$50.03")
    expect(_row(page, "cost-table", "Unattributed")).to_be_visible()
    expect(page.get_by_test_id("tile-spend")).to_contain_text("$812.40")
    expect(page.get_by_test_id("tile-spend")).to_contain_text("of $1,050.00 budgeted")
    expect(page.get_by_test_id("tile-cache")).to_contain_text("$4,230.00")
    expect(page.get_by_test_id("tile-compression")).to_contain_text("$90.06")
    expect(page.get_by_test_id("tile-forecast")).to_contain_text("$1,624.80")  # totals.forecast_micros, not a sum here
    expect(_row(page, "cost-table", "Finance")).to_contain_text("$804.20")
    # a blocked workspace (budget.rs: block / budget_exhausted) has no forecast: "—" (spec 7.3 wireframe)
    expect(_row(page, "cost-table", "Support").locator("td").nth(4)).to_have_text("—")
    expect(_row(page, "cost-table", "Research").locator("td").nth(4)).to_have_text("$720.54")
    expect(page.get_by_label("Window")).to_have_value("period")
    assert errors == []
    page.close()


def test_budgets_tab_sets_support_warn_then_block_with_consequence_and_bound(browser):  # noqa: F811
    api = CostApi()
    page, errors = _open(browser, api, "/account/cost/budgets")
    expect(page.get_by_role("tab", name="Budgets")).to_have_attribute("aria-selected", "true")
    legacy = _row(page, "budgets-table", "Legacy")
    expect(legacy).to_contain_text("Archived")  # the workspace's state is not hidden by the budget's status
    assert legacy.get_by_role("button", name="Edit the budget of Legacy").count() == 0
    page.get_by_role("button", name="+ Set budget").click()
    dlg = page.get_by_test_id("create-dialog")
    options = dlg.get_by_label("Workspace").locator("option").all_inner_texts()
    assert "Support" in options and "Legacy" not in options  # an archived workspace gets no new budget
    dlg.get_by_label("Workspace").select_option("ws_sup")
    dlg.get_by_label("Monthly limit (USD)").fill("50")
    expect(dlg.get_by_test_id("enforce-line")).to_have_text(WARN_LINE)
    assert dlg.get_by_test_id("bound-line").count() == 0
    dlg.get_by_label("At the limit").select_option("block")
    expect(dlg.get_by_test_id("enforce-line")).to_have_text(BLOCK_LINE)
    expect(dlg.get_by_test_id("bound-line")).to_have_text(BOUND_LINE)
    dlg.get_by_role("button", name="Save").click()
    expect(page.get_by_test_id("action-status")).to_have_text("Budget saved; applies on every proxy within 2 s")
    assert api.writes == [("PUT", "/api/account/budgets/ws_sup",
                           {"limit_usd": "50", "warn_pct": 80, "enforce": "block"})]
    support = _row(page, "budgets-table", "Support")
    expect(support).to_contain_text("$50.00")
    expect(support).to_contain_text("block")
    expect(support.get_by_test_id("used-bar")).to_have_attribute("data-status", "ok")
    assert errors == []
    page.close()


def test_support_detail_shows_principals_models_and_daily(browser):  # noqa: F811
    api = CostApi()
    page, errors = _open(browser, api, "/account/cost")
    _row(page, "cost-table", "Support").get_by_role("link", name="Support").click()
    expect(page).to_have_url(BASE + "/account/cost/w/ws_sup")
    expect(page.get_by_test_id("cost-ws-budget")).to_contain_text("$50.03 of $50.00")
    expect(page.get_by_test_id("cost-ws-budget").get_by_test_id("used-bar")).to_have_attribute("data-status", "blocked")
    expect(page.get_by_test_id("cost-ws-reconciliation")).to_contain_text("matches")
    expect(page.get_by_test_id("cost-ws-forecast")).to_have_text("—")  # blocked: no forecast
    expect(page.get_by_test_id("cost-ws-principals")).to_contain_text("dana")
    page.get_by_role("tab", name="Models").click()
    expect(page).to_have_url(BASE + "/account/cost/w/ws_sup/models")
    expect(page.get_by_test_id("cost-ws-models")).to_contain_text("claude-sonnet-4-5")
    page.get_by_role("tab", name="Daily").click()
    expect(page.get_by_test_id("cost-ws-daily")).to_contain_text("2026-10-19")
    expect(page.get_by_test_id("cost-ws-daily")).to_contain_text("$25.03")
    assert errors == []
    page.close()


def test_cost_detail_tells_not_found_from_an_error_and_retries(browser):  # noqa: F811
    api = CostApi()
    api.detail_fails = [404]
    page, errors = _open(browser, api, "/account/cost/w/ws_sup")
    expect(page.get_by_test_id("cost-ws-not-found")).to_contain_text("Workspace not found")
    assert page.get_by_test_id("cost-ws-error").count() == 0
    page.close()

    api = CostApi()
    api.detail_fails = [500]
    page, errors = _open(browser, api, "/account/cost/w/ws_sup")
    err = page.get_by_test_id("cost-ws-error")
    expect(err).to_contain_text("Could not load this workspace's cost")
    expect(page.get_by_text("Workspace not found")).to_have_count(0)
    err.get_by_role("button", name="Retry").click()
    expect(page.get_by_test_id("cost-ws-budget")).to_contain_text("$50.03 of $50.00")
    assert api.paths.count("/api/account/cost/ws_sup") == 2
    assert errors == []
    page.close()


def test_settings_tab_shows_the_fail_switch_and_its_line(browser):  # noqa: F811
    page, errors = _open(browser, CostApi(), "/account/cost/settings")
    group = page.get_by_role("radiogroup", name="When spend is unknown")
    expect(group.get_by_label("Fail open")).to_be_checked()
    expect(group.get_by_label("Fail closed")).not_to_be_checked()
    expect(page.get_by_test_id("cost-fail-line")).to_have_text(FAIL_OPEN_LINE)
    assert errors == []
    page.close()


# ---- shared mode: a member's workspace Overview ----

def test_a_members_overview_shows_the_budget_tile_amber_at_warning_red_when_blocked(browser):  # noqa: F811
    api = CostApi(role="viewer", org_wide=False)
    page, errors = _open(browser, api, "/w/ws_sup")
    tile = page.get_by_test_id("budget-tile")
    expect(tile).to_have_attribute("data-status", "warning")
    expect(tile).to_contain_text("$41.00 / $50.00")
    expect(tile).to_contain_text("resets 1 Nov")
    expect(tile.locator(".text-amber-300")).to_have_count(1)
    api.tile = SUP_BLOCKED
    page.reload()
    tile = page.get_by_test_id("budget-tile")
    expect(tile).to_have_attribute("data-status", "blocked")
    expect(tile).to_contain_text("$50.03 / $50.00")
    expect(tile.locator(".text-red-300")).to_have_count(1)
    api.tile = NO_BUDGET
    page.reload()
    expect(page.get_by_test_id("budget-tile")).to_contain_text("No budget")
    assert "/api/w/ws_sup/budget" in api.paths
    assert not [p for p in api.paths if p.startswith("/api/account/")], "a member never reads the Account API"
    assert page.locator('a[href^="/account/cost"]').count() == 0
    assert errors == []
    page.close()


def test_a_non_member_gets_no_workspace_and_no_budget_tile(browser):  # noqa: F811
    api = CostApi(role="viewer", org_wide=False, member_of=("ws_fin",))
    page, errors = _open(browser, api, "/w/ws_sup")
    expect(page.get_by_text("Workspace not found")).to_be_visible()
    assert page.get_by_test_id("budget-tile").count() == 0
    assert "/api/w/ws_sup/budget" not in api.paths
    assert errors == []
    page.close()


# ---- local mode: no page, no item, no tile ----

def test_local_mode_has_no_cost_page_item_or_budget_tile(browser):  # noqa: F811
    api = CostApi(mode="local")
    page, errors = _open(browser, api, "/account/cost")
    expect(page.get_by_test_id("account-unavailable")).to_contain_text("Available in shared mode")
    for path in ("/account/cost", "/"):
        page.goto(BASE + path)
        expect(page.get_by_test_id("breadcrumbs")).to_be_visible()
        page.wait_for_load_state("networkidle")
        hrefs = page.eval_on_selector_all("a[href]", "els => els.map(e => e.getAttribute('href'))")
        assert not [h for h in hrefs if h.startswith("/account/cost")], (path, hrefs)
        assert page.get_by_test_id("budget-tile").count() == 0
    assert not [p for p in api.paths if "/budget" in p and p.startswith(("/api/w/", "/api/account/"))
                or p.startswith("/api/account/cost")], api.paths
    assert errors == []
    page.close()
