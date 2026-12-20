"""Browser checks of the data sources panel, the header chip, the path label and the legacy clean-up against a REAL
throwaway dashboard (port 18793) on a scratch Postgres database, with a fake proxy for the sources route (never the live
proxy on 8760 or the live dashboard on 8741): Settings panel, chip colours, Runs path badge and filter, legacy greyed,
the Overview split and coverage figure, the Run page badge, and Connect's "last seen via"."""
from __future__ import annotations

import json
import os
import time
import uuid

import pytest

from _dash import make_user
from _live_dash import Server, apply_schemas
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler.dashboard import server as dash_server
from context_compiler.dashboard.auth import Role
from test_sources import _FakeProxy

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = [pytest.mark.browser, requires_postgres]

PORT = 18793  # a throwaway dashboard: never the live 8741


def _seed(dsn):
    import psycopg
    from context_compiler.metrics.postgres import _RUN_DEFAULTS, UPSERT_RUN_SQL
    now = time.time()
    ids = {k: str(uuid.uuid4()) for k in ("proxy", "embedded", "old", "legacy")}
    rows = {
        "proxy": dict(title="Proxy run", client="claude_code", path="proxy", origin="human", compression_usd_saved=0.4),
        "embedded": dict(title="Embedded run", client="sdk", path="embedded", origin="unknown", origin_reason="no_prompt"),
        "old": dict(title="Old run without a path", client="claude_code", origin="human"),
        "legacy": dict(title="Legacy run", client="legacy", origin="legacy"),
    }
    with psycopg.connect(dsn, autocommit=True) as c:
        for k, kw in rows.items():
            c.execute(UPSERT_RUN_SQL, {**_RUN_DEFAULTS, "run_id": ids[k], "parent_run_id": None, "started_at": now - 600,
                                       "ended_at": now - 60, "requests": 2, "model": "claude-haiku-4-5", **kw})
            c.execute("INSERT INTO cc_llm_usage (agent_id, model, input_tokens, output_tokens, run_id) "
                      "VALUES ('', 'claude-haiku-4-5', 1000, 100, %s::uuid)", (ids[k],))
    return ids


@pytest.fixture(scope="module")
def live():
    proxy = _FakeProxy({"version": {"version": "0.2.0-alpha.1", "core": "0.2.0-alpha.1", "commit": "x", "match": True},
                        "loader": {"failures": 0}, "mcp_gateway": {"enabled": False}, "a2a_gateway": {"enabled": False},
                        "otel": {"enabled": False, "available": False, "reason": "disabled"}, "debug": {"enabled": False},
                        "recent_clients": [{"ts": time.time(), "workspace": "ws_default", "route": "/v1/messages",
                                            "status": 200, "client": "x", "model": "m", "token_id": ""}]})
    old = os.environ.get("CC_PROXY_URL")
    os.environ["CC_PROXY_URL"] = proxy.url
    with scratch_dsn("cc_sources_ui") as dsn:
        apply_schemas(dsn)
        ids = _seed(dsn)
        app = dash_server.create_app(dsn, bind_host="127.0.0.1")
        admin = make_user(app, Role.ADMIN)
        srv = Server(app, PORT).start()
        try:
            yield srv, admin, ids, proxy
        finally:
            srv.stop()
            proxy.close()
            if old is None:
                os.environ.pop("CC_PROXY_URL", None)
            else:
                os.environ["CC_PROXY_URL"] = old


@pytest.fixture(autouse=True)
def _the_fake_proxy_url(live, monkeypatch):
    """conftest's per-test guard points CC_PROXY_URL at a closed port after the module's `live` fixture set it; the
    dashboard reads the variable on every call, so put the fake proxy's URL back for the length of each test."""
    monkeypatch.setenv("CC_PROXY_URL", live[3].url)


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def page(browser, live):
    srv, admin, ids, proxy = live
    ctx = browser.new_context(base_url=srv.url)
    ctx.add_init_script(f"localStorage.setItem('cc_auth_token', {json.dumps(admin.token)})")
    pg = ctx.new_page()
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    yield pg
    ctx.close()


def test_chip_is_green_and_the_sources_panel_lists_every_source(page):
    # the panel moved from Settings to Connect > Sources (page consolidation); the chip opens it
    page.goto("/connect/sources")
    chip = page.get_by_test_id("sources-chip")
    expect(chip).to_have_attribute("href", __import__("re").compile(r"/connect/sources$"))  # under the workspace
    expect(chip).to_have_attribute("data-colour", "green")
    expect(page.get_by_test_id("sources-panel")).to_be_visible()
    expect(page.get_by_test_id("source-proxy")).to_have_attribute("data-state", "ok")
    expect(page.get_by_test_id("source-proxy")).to_contain_text("Version 0.2.0-alpha.1")
    for sid, state in (("embedded", "not_configured"), ("mcp", "off"), ("a2a", "off"), ("otel", "not_configured"), ("debug", "off")):
        expect(page.get_by_test_id(f"source-{sid}")).to_have_attribute("data-state", state)
    expect(page.get_by_test_id("source-embedded")).to_contain_text("Not set up or never seen")
    assert page.errors == []


def test_settings_says_the_panel_moved_and_links_to_it(page):
    page.goto("/settings")
    expect(page.get_by_test_id("sources-panel")).to_have_count(0)
    expect(page.get_by_test_id("sources-moved")).to_contain_text("moved")
    page.get_by_test_id("sources-moved-link").click()
    expect(page).to_have_url(__import__("re").compile(r"/connect/sources$"))
    expect(page.get_by_test_id("sources-panel")).to_be_visible()
    expect(page.get_by_test_id("sources-chip")).to_be_visible()  # the chip stays in the header
    assert page.errors == []


def test_the_old_playground_address_lands_on_the_connect_tab(page):
    page.goto("/playground?x=1")
    expect(page).to_have_url(__import__("re").compile(r"/connect/playground\?x=1$"))


def test_a_proxy_that_is_not_ready_turns_the_chip_red_with_why(page, live):
    srv, admin, ids, proxy = live
    page.goto("/connect/sources")
    expect(page.get_by_test_id("sources-chip")).to_have_attribute("data-colour", "green")
    proxy.ready = (503, {"ready": False, "checks": ["db_unreachable"]})
    try:
        page.get_by_test_id("sources-refresh").click()
        chip = page.get_by_test_id("sources-chip")
        expect(chip).to_have_attribute("data-colour", "red")
        expect(chip).to_have_attribute("aria-label", __import__("re").compile("not ready: db_unreachable"))
        expect(page.get_by_test_id("source-proxy")).to_have_attribute("data-state", "down")
    finally:
        proxy.ready = (200, {"ready": True, "checks": []})
    page.get_by_test_id("sources-refresh").click()
    expect(page.get_by_test_id("sources-chip")).to_have_attribute("data-colour", "green")


def test_runs_list_shows_path_badges_legacy_greyed_and_filters_by_path(page, live):
    srv, admin, ids, proxy = live
    page.goto("/runs")
    expect(page.get_by_text("Proxy run")).to_be_visible()
    paths = {r.get_attribute("data-path") for r in page.get_by_test_id("run-path").all()}
    assert paths == {"proxy", "embedded", "unrecorded"}
    expect(page.get_by_text("Legacy run")).to_be_visible()
    expect(page.locator("table").get_by_text("recorded before classification").first).to_be_visible()
    page.get_by_test_id("runs-path-filter").select_option("embedded")
    expect(page.get_by_text("Embedded run")).to_be_visible()
    expect(page.get_by_text("Proxy run")).to_have_count(0)
    page.get_by_test_id("runs-path-filter").select_option("unrecorded")
    expect(page.get_by_text("Old run without a path")).to_be_visible()
    expect(page.get_by_text("Embedded run")).to_have_count(0)
    page.goto("/runs?origin=legacy")
    expect(page.get_by_text("Legacy run")).to_be_visible()
    expect(page.get_by_text("Proxy run")).to_have_count(0)
    assert page.errors == []


def test_run_page_shows_the_path_badge(page, live):
    srv, admin, ids, proxy = live
    page.goto(f"/runs/{ids['embedded']}")
    expect(page.get_by_test_id("run-path")).to_have_attribute("data-path", "embedded")
    page.goto(f"/runs/{ids['old']}")
    expect(page.get_by_test_id("run-path")).to_have_attribute("data-path", "unrecorded")
    assert page.errors == []


def test_overview_splits_by_path_and_reports_coverage_without_legacy(page):
    page.goto("/")
    split = page.get_by_test_id("path-split")
    expect(split).to_be_visible()
    split.get_by_role("button").first.click()  # the "By path" section starts folded
    for p in ("proxy", "embedded", "unrecorded"):
        expect(page.get_by_test_id(f"path-row-{p}")).to_be_visible()
    cov = page.get_by_test_id("origin-coverage")
    expect(cov).to_contain_text("66.7% decided")  # 1 undecided of 3 classifiable runs; the legacy run is left out
    expect(cov).to_contain_text("1 of 3 classifiable runs unknown")
    expect(cov).to_contain_text("recorded before classification, left out")
    expect(page.get_by_test_id("origin-reasons")).to_contain_text("no prompt seen")
    assert page.errors == []


def test_connect_page_says_which_path_was_seen_last(page):
    page.goto("/connect")
    expect(page.get_by_test_id("connect-via")).to_contain_text("Last seen via")
    assert page.errors == []
