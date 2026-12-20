"""C3 and C5 in a real browser against a REAL throwaway dashboard (port 18799, shared mode) on a scratch Postgres
database: no mocked API.
- A second visit to a heavy page shows the last answer at once with an "updated N s ago" marker while the read runs again.
- The remembered answers are dropped when the workspace changes (nothing of workspace A is shown while B loads).
- Polling stops while the page is hidden and refreshes once when it is shown again."""
from __future__ import annotations

import json
import os
import time

import pytest

from _dash import make_user
from _live_dash import Server
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store
from context_compiler import workspace_store
from context_compiler.dashboard import server as dash_server
from context_compiler.dashboard.auth import Role

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = [pytest.mark.browser, requires_postgres]

PORT = 18799  # never the live 8741


@pytest.fixture(scope="module")
def live():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    old = os.environ.get("CC_INSTALL_MODE")
    os.environ["CC_INSTALL_MODE"] = "shared"
    try:
        with scratch_dsn("cc_live_swr") as dsn:
            with psycopg.connect(dsn) as conn:
                conn.execute(SCHEMA_SQL)
                store.ensure_schema(conn)
                conn.commit()
            app = dash_server.create_app(dsn, bind_host="127.0.0.1")
            admin = make_user(app, Role.ADMIN)
            with psycopg.connect(dsn) as conn:
                workspace_store.mirror_users(conn, [(admin.name, Role.ADMIN, True)], complete=False)
                workspace_store.set_member(conn, "ws_default", admin.name, "admin", "setup")
                other = workspace_store.create_workspace(conn, "Second", "", [], None, [], [admin.name], False, "setup")
                conn.commit()
            srv = Server(app, PORT).start()
            try:
                yield srv, admin, other
            finally:
                srv.stop()
    finally:
        if old is None:
            os.environ.pop("CC_INSTALL_MODE", None)
        else:
            os.environ["CC_INSTALL_MODE"] = old


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def page(browser, live):
    srv, admin, _ = live
    ctx = browser.new_context(base_url=srv.url)
    ctx.add_init_script(f"localStorage.setItem('cc_auth_token', {json.dumps(admin.token)})")
    pg = ctx.new_page()
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    yield pg
    ctx.close()


def go(page, path):
    """An in-app navigation (no reload), so the in-memory store survives it."""
    page.evaluate("p => { window.history.pushState({}, '', p); window.dispatchEvent(new PopStateEvent('popstate')) }", path)


def hold(page, pattern):
    """Park every request matching `pattern` until released: a slow server."""
    held = []
    page.route(pattern, lambda route: held.append(route))

    def release():
        while held:
            held.pop().continue_()
    return held, release


def test_second_visit_shows_the_last_answer_at_once_then_refreshes(page, live):
    page.goto("/w/ws_default/overview")
    marker = page.get_by_test_id("updated-ago")
    expect(marker).to_have_attribute("data-kind", "fresh", timeout=20000)  # first visit: loaded, nothing stale
    go(page, "/w/ws_default/runs")
    expect(page.get_by_test_id("updated-ago")).to_have_count(0)
    held, release = hold(page, "**/api/overview*")
    go(page, "/w/ws_default/overview")
    # The read is still parked, yet the page already shows the earlier answer, marked, never as current.
    expect(marker).to_have_attribute("data-kind", "refreshing", timeout=3000)
    expect(marker).to_contain_text("updated")
    expect(page.get_by_role("heading", name="Overview").first).to_be_visible()
    assert held, "the refresh request was parked, not skipped"
    release()
    expect(marker).to_have_attribute("data-kind", "fresh", timeout=20000)
    assert page.errors == []


def test_a_failed_refresh_keeps_the_earlier_answer_with_a_note(page, live):
    page.goto("/w/ws_default/overview")
    expect(page.get_by_test_id("updated-ago")).to_have_attribute("data-kind", "fresh", timeout=20000)
    go(page, "/w/ws_default/runs")
    page.route("**/api/overview*", lambda route: route.fulfill(status=500, content_type="application/json", body='{"error":"database busy"}'))
    go(page, "/w/ws_default/overview")
    marker = page.get_by_test_id("updated-ago")
    expect(marker).to_have_attribute("data-kind", "failed", timeout=10000)
    expect(marker).to_contain_text("Refresh failed")
    expect(marker).to_contain_text("showing earlier data")
    expect(page.get_by_role("heading", name="Overview").first).to_be_visible()  # the page is still there


def test_remembered_answers_are_cleared_on_a_workspace_switch(page, live):
    _, _, other = live
    page.goto("/w/ws_default/overview")
    expect(page.get_by_test_id("updated-ago")).to_have_attribute("data-kind", "fresh", timeout=20000)
    held, release = hold(page, "**/api/overview*")
    go(page, f"/w/{other}/overview")
    page.wait_for_timeout(1500)
    # Nothing of the first workspace is shown for the second while its own read is parked.
    expect(page.get_by_test_id("updated-ago")).to_have_count(0)
    assert held
    release()
    expect(page.get_by_test_id("updated-ago")).to_have_attribute("data-kind", "fresh", timeout=20000)
    # And back: the first workspace's answer was dropped too, so it loads again instead of showing an old one.
    held, release = hold(page, "**/api/overview*")
    go(page, "/w/ws_default/overview")
    page.wait_for_timeout(1500)
    expect(page.get_by_test_id("updated-ago")).to_have_count(0)
    release()


def _visibility(page, hidden):
    page.evaluate("""h => {
        Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => (h ? 'hidden' : 'visible') })
        Object.defineProperty(document, 'hidden', { configurable: true, get: () => h })
        document.dispatchEvent(new Event('visibilitychange'))
    }""", hidden)


def test_polling_pauses_while_hidden_and_refreshes_on_show(page, live):
    hits = []
    page.on("request", lambda r: hits.append(time.monotonic()) if "/v1/debug/paused" in r.url else None)
    page.goto("/w/ws_default/debug")
    page.wait_for_timeout(8000)  # a 3 s cadence while visible
    visible = len(hits)
    assert visible >= 2, hits
    _visibility(page, True)
    page.wait_for_timeout(500)
    frozen = len(hits)
    page.wait_for_timeout(10000)
    assert len(hits) == frozen, "no request while the page is hidden"
    _visibility(page, False)
    page.wait_for_timeout(1500)
    assert len(hits) == frozen + 1, "exactly one refresh when shown again"
    page.wait_for_timeout(4500)
    assert len(hits) >= frozen + 2, "and the cadence resumed"
