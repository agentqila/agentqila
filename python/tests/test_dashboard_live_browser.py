"""Browser checks against a REAL throwaway dashboard (port 18741) on a scratch Postgres database: no mocked API.
Seeded with a session of runs, tool decisions over 12 tools, attachment events, guard events, a breakpoint event and
real sign-ins. Covers the pages added or changed after the review: Tool decisions, Attachments, Guard run limits,
the Admin sign-ins tab, the not-found route, the table filter at 10 rows or more, the scope search, an info tip, and
the Debugger's rollback when a breakpoint save is refused."""
from __future__ import annotations

import json

import pytest

from _dash import make_user
from _live_dash import Server, apply_schemas, seed_rows
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler.dashboard import server as dash_server
from context_compiler.dashboard.auth import Role

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = [pytest.mark.browser, requires_postgres]

PORT = 18741  # a throwaway dashboard: never the live 8741


@pytest.fixture(scope="module")
def live():
    import requests
    with scratch_dsn("cc_live_dash") as dsn:
        apply_schemas(dsn)
        ids = seed_rows(dsn)
        ids.dsn = dsn
        app = dash_server.create_app(dsn, bind_host="127.0.0.1")
        admin = make_user(app, Role.ADMIN)
        srv = Server(app, PORT).start()
        # real sign-ins for the audit tab: one good, one wrong password
        requests.post(f"{srv.url}/api/auth/login", json={"username": admin.name, "password": admin.password}, timeout=10)
        requests.post(f"{srv.url}/api/auth/login", json={"username": admin.name, "password": "wrong-password-xyz"}, timeout=10)
        try:
            yield srv, admin, ids
        finally:
            srv.stop()


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def page(browser, live):
    srv, admin, ids = live
    ctx = browser.new_context(base_url=srv.url)
    ctx.add_init_script(f"localStorage.setItem('cc_auth_token', {json.dumps(admin.token)})")
    pg = ctx.new_page()
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    yield pg
    ctx.close()


def test_tool_decisions_page_shows_the_seeded_decisions(page):
    page.goto("/tool-decisions")
    expect(page.get_by_test_id("tool-decisions-page")).to_be_visible()
    expect(page.get_by_test_id("tool-decisions-outcomes")).to_contain_text("Refused by the user")
    expect(page.get_by_test_id("tool-decisions-tools")).to_contain_text("Tool05")
    assert page.errors == []


def test_attachments_page_shows_uploads_and_inclusions(page):
    page.goto("/attachments")
    expect(page.get_by_test_id("attachments-page")).to_be_visible()
    expect(page.get_by_test_id("attachments-uploads")).to_contain_text("2")
    expect(page.get_by_test_id("attachments-inclusions")).to_contain_text("7")
    expect(page.get_by_test_id("attachments-estimate")).to_contain_text("estimated")


def test_table_filter_appears_at_ten_rows_and_narrows(page):
    page.goto("/tool-decisions")
    box = page.get_by_test_id("tool-decisions-tools").get_by_test_id("table-filter-input")
    expect(box).to_be_visible()  # 13 tool rows
    box.fill("Tool03")
    expect(page.get_by_test_id("table-filter-count")).to_contain_text("1 of 13")
    expect(page.get_by_test_id("tool-decisions-tools")).not_to_contain_text("Tool07")


def test_a_short_table_has_no_filter(page):
    page.goto(f"/attachments")
    expect(page.get_by_test_id("attachments-page")).to_be_visible()
    expect(page.get_by_test_id("table-filter")).to_have_count(0)


def test_scope_bar_narrows_tool_decisions_to_a_session_by_url(page, live):
    srv, admin, ids = live
    page.goto(f"/tool-decisions?session={ids.session}")
    expect(page.get_by_test_id("scope-crumbs")).to_contain_text("Session")
    expect(page.get_by_test_id("tool-decisions-tools")).to_contain_text("Tool11")
    expect(page.get_by_test_id("tool-decisions-tools")).not_to_contain_text("Bash")  # belongs to the other session
    page.get_by_test_id("scope-widen").click()
    expect(page.get_by_test_id("tool-decisions-tools")).to_contain_text("Bash")


def test_scope_search_finds_a_session_and_narrows_attachments(page, live):
    srv, admin, ids = live
    page.goto("/attachments")
    page.get_by_test_id("scope-search-toggle").click()
    page.get_by_label("Search by Session ID, title or client").fill("walkthrough")
    page.get_by_test_id("session-list").get_by_role("button").first.click()
    expect(page).to_have_url(__import__("re").compile(r"session=sess-browser-1"))
    expect(page.get_by_test_id("attachments-inclusions")).to_contain_text("4")  # only the session's runs
    expect(page.get_by_test_id("attachments-uploads")).to_contain_text("2")


def test_an_info_tip_opens_on_hover(page, live):  # the page shows decisions once the live world has some
    page.goto("/tool-decisions")
    tips = page.locator('[data-testid="info-tip"] button:visible')
    expect(tips.first).to_be_visible()
    expect(page.get_by_role("tooltip")).to_have_count(0)  # hidden until asked for
    tips.first.hover()
    expect(page.get_by_role("tooltip").first).to_be_visible()


def test_guard_limits_are_rows_of_the_rules_list_and_edit_and_reset(page):
    page.goto("/guard")
    row = page.locator("[data-testid^='limit-session']").first
    expect(row).to_be_visible()
    row.get_by_role("button", name="Edit").click()
    panel = page.locator("[data-testid^='limit-panel-']").first
    warn = panel.get_by_role("textbox").first
    warn.fill("7")
    panel.get_by_role("button", name="Save").click()
    expect(page.get_by_test_id("guard-limits-note")).to_contain_text("saved")
    expect(page.locator("[data-testid^='limit-changed-']").first).to_be_visible()
    panel.get_by_role("button", name="Reset").click()
    page.get_by_test_id("confirm-dialog").get_by_role("button", name="Reset to default").click()
    expect(page.get_by_test_id("guard-limits-note")).to_contain_text("back to its default")


def test_sign_ins_tab_lists_the_real_sign_ins_and_a_failure(page, live):
    srv, admin, ids = live
    page.goto("/admin/audit")
    page.get_by_test_id("audit-tab-signins").click()
    tab = page.get_by_test_id("audit-signins")
    expect(tab).to_contain_text("Signed in")
    expect(tab).to_contain_text("Failed sign-in")
    expect(tab).to_contain_text(admin.name)
    assert "wrong-password-xyz" not in tab.inner_text()


def test_an_unknown_route_lands_on_the_workspace_overview_not_a_blank_page(page):
    # a path no page owns is sent to the workspace Overview (the walkthrough pins the same for /w/<ws>/no-such-page)
    page.goto("/this/does/not/exist")
    expect(page.get_by_test_id("breadcrumbs")).to_be_visible()
    expect(page).to_have_url(__import__("re").compile(r"/w/[^/]+/?$"))


def test_debugger_lists_the_seeded_breakpoint_event(page):
    page.goto("/debugger")
    expect(page.get_by_text("seeded-watch")).to_be_visible()


def test_debugger_rolls_back_a_breakpoint_the_server_refused(page):
    page.route("**/api/breakpoints/configure", lambda route: route.fulfill(status=500, content_type="application/json", body="{}"))
    page.goto("/debugger")
    page.get_by_placeholder("Name").fill("will-not-stick")
    page.get_by_role("button", name="Add", exact=True).click()
    expect(page.get_by_role("alert")).to_contain_text("Breakpoints not saved")
    expect(page.get_by_text("will-not-stick")).to_have_count(0)  # the old (empty) list is back


def test_debugger_keeps_a_breakpoint_the_server_accepted(page, live):
    page.goto("/debugger")
    page.get_by_placeholder("Name").fill("kept-condition")
    page.get_by_role("button", name="Add", exact=True).click()
    expect(page.get_by_text("kept-condition")).to_be_visible()
    # the real server stored it: the proxy's loader reads this store
    import psycopg
    from context_compiler.breakpoint_store import load_conditions
    srv, admin, ids = live
    assert [c.name for c in load_conditions(lambda: psycopg.connect(ids.dsn))] == ["kept-condition"]
