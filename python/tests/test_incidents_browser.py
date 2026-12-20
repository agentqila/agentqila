"""Browser check of the Incidents page (I-5) against a REAL throwaway dashboard (port 18796) on a scratch Postgres
database (never the live 8741 / 8760 or the live database): the detector off state with its why and how, the warming
state, the on state with a badge, the list, the Explain panel, acknowledge and resolve behind a confirmation, a viewer's
disabled buttons, and the sidebar badge that exists only while the detector is on and has history."""
from __future__ import annotations

import contextlib
import json
import time

import pytest

from _dash import make_user
from _live_dash import Server, apply_schemas
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import incident_store as st
from context_compiler.dashboard import server as dash_server
from context_compiler.dashboard.auth import Role

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = [pytest.mark.browser, requires_postgres]
core = pytest.importorskip("context_compiler._core")
if not hasattr(core, "baseline_lifecycle"):
    pytest.skip("core built before the incident lifecycle", allow_module_level=True)

PORT = 18796  # a throwaway dashboard: never the live 8741
H = 3600
NOW = int(time.time())
HISTORY = """
insert into cc_llm_usage (created_at, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, latency_ms)
select now() - h * interval '1 hour', 1000, 9000, 100, 500, 800 from generate_series(0, 10 * 24) h
"""


def an(series, start, **kw):
    return {"series": series, "scope": "all", "window_start": start, "window_end": start + H, "observed": 0.38,
            "baseline": 0.04, "mad": 0.01, "robust_z": 9.5, "index": 1, **kw}


@pytest.fixture(scope="module")
def dsn():
    import psycopg
    with scratch_dsn("cc_inc_ui") as d:
        apply_schemas(d)
        with psycopg.connect(d) as c:
            st.record_anomalies(c, [an("cache_miss_rate", NOW - 5 * H), an("latency_ms", NOW - 40 * H, observed=2400.0, baseline=800.0, mad=20.0)], NOW,
                                links=lambda a: ["44444444-4444-4444-4444-444444444444"])
        yield d


@contextlib.contextmanager
def serve(dsn, monkeypatch_env):
    app = dash_server.create_app(dsn, bind_host="127.0.0.1")
    users = {"admin": make_user(app, Role.ADMIN), "viewer": make_user(app, Role.VIEWER)}
    srv = Server(app, PORT).start()
    try:
        yield srv, users
    finally:
        srv.stop()


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def new_page(browser, srv, user):
    ctx = browser.new_context(base_url=srv.url)
    ctx.add_init_script(f"localStorage.setItem('cc_auth_token', {json.dumps(user.token)})")
    pg = ctx.new_page()
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    return ctx, pg


def test_off_then_warming_then_on_with_history(browser, dsn, monkeypatch):
    import psycopg
    monkeypatch.delenv("CC_ANOMALY", raising=False)
    with serve(dsn, None) as (srv, users):
        ctx, pg = new_page(browser, srv, users["admin"])
        pg.goto("/incidents")
        # definitions in the (collapsed) glossary, in plain words; examples in the info tooltip
        expect(pg.get_by_test_id("definition-anomaly")).to_contain_text("far from its own history")
        expect(pg.get_by_test_id("definition-incident")).to_contain_text("needs a person")
        expect(pg.get_by_test_id("definition-incident")).to_contain_text("Example:")  # the example is in the info tooltip
        # off: honest state, why this is empty (the register text) and how to turn it on
        expect(pg.get_by_test_id("detector-state")).to_have_attribute("data-state", "off")
        expect(pg.get_by_test_id("detector-headline")).to_contain_text("The detector is off")
        expect(pg.get_by_test_id("detector-enable")).to_contain_text("Incident detector")
        expect(pg.get_by_test_id("detector-enable")).to_contain_text("1.57")
        expect(pg.get_by_test_id("detector-enable").get_by_test_id("no-data")).to_contain_text("anomaly detector is off")
        # the stored incidents are still listed (they exist), the badge is not drawn
        expect(pg.get_by_test_id("incident-row")).to_have_count(2)
        expect(pg.get_by_test_id("incidents-badge")).to_have_count(0)
        assert pg.errors == []
        ctx.close()
        # on, but no usage history yet: warming up, no badge
        monkeypatch.setenv("CC_ANOMALY", "on")
        ctx, pg = new_page(browser, srv, users["admin"])
        pg.goto("/incidents")
        expect(pg.get_by_test_id("detector-state")).to_have_attribute("data-state", "warming")
        expect(pg.get_by_test_id("detector-headline")).to_contain_text("Warming up")
        expect(pg.get_by_test_id("too-little-history")).to_contain_text("series with too little history")
        expect(pg.get_by_test_id("incidents-badge")).to_have_count(0)
        ctx.close()
    with psycopg.connect(dsn) as c:
        c.execute(HISTORY)
        c.commit()
    with serve(dsn, None) as (srv, users):  # a fresh app: the history answer is cached for a minute
        ctx, pg = new_page(browser, srv, users["admin"])
        pg.goto("/incidents")
        expect(pg.get_by_test_id("detector-state")).to_have_attribute("data-state", "watching")
        expect(pg.get_by_test_id("detector-headline")).to_contain_text("watching")
        expect(pg.get_by_test_id("incidents-badge")).to_have_text("2")
        # chips and the list
        expect(pg.get_by_role("button", name="Open (2)")).to_be_visible()
        pg.get_by_role("button", name="Resolved (0)").click()
        expect(pg.get_by_test_id("incidents-empty")).to_contain_text("No incident matches this filter")
        pg.get_by_role("button", name="All (2)").click()
        row = pg.get_by_test_id("incident-row").filter(has_text="Cache-miss rate")
        row.get_by_role("button", name="Explain").click()
        ex = pg.get_by_test_id("incident-explain")
        expect(ex.get_by_test_id("explain-what")).to_contain_text("38.0%")
        expect(ex.get_by_test_id("explain-versus")).to_contain_text("4.0%")
        expect(ex.get_by_test_id("explain-why")).to_contain_text("Cache misses")
        expect(ex.get_by_test_id("explain-todo")).to_contain_text("Cache page")
        expect(ex.get_by_test_id("explain-runs")).to_contain_text("44444444")
        expect(ex.get_by_test_id("explain-events")).to_contain_text("Opened")
        # acknowledge behind a confirmation
        ex.get_by_role("button", name="Acknowledge").click()
        expect(pg.get_by_test_id("confirm-dialog")).to_contain_text("recorded in the audit log")
        pg.get_by_test_id("confirm-dialog").get_by_role("button", name="Cancel").click()
        expect(pg.get_by_test_id("confirm-dialog")).to_have_count(0)
        ex.get_by_role("button", name="Acknowledge").click()
        pg.get_by_test_id("confirm-dialog").get_by_role("button", name="Acknowledge").click()
        expect(pg.get_by_test_id("incident-explain").get_by_test_id("explain-events")).to_contain_text("Acknowledged")
        expect(pg.get_by_role("button", name="Acknowledged (1)")).to_be_visible()
        # resolve
        pg.get_by_test_id("incident-explain").get_by_role("button", name="Resolve").click()
        pg.get_by_test_id("confirm-dialog").get_by_role("button", name="Resolve").click()
        expect(pg.get_by_role("button", name="Resolved (1)")).to_be_visible()
        expect(pg.get_by_test_id("incident-actions")).to_contain_text("Resolved.")
        # one incident left unresolved: the badge follows (it refreshes every 60 s, so reload)
        pg.reload()
        expect(pg.get_by_test_id("incidents-badge")).to_have_text("1")
        # detections tab
        pg.get_by_role("tab", name="Detections").click()
        expect(pg.get_by_test_id("detections")).to_contain_text("cache_miss_rate")
        assert pg.errors == []
        ctx.close()
        # a viewer sees the same list but cannot change anything: disabled buttons with the reason
        ctx, pg = new_page(browser, srv, users["viewer"])
        pg.goto("/incidents")
        pg.get_by_test_id("incident-row").filter(has_text="Latency").get_by_role("button", name="Explain").click()
        acts = pg.get_by_test_id("incident-actions")
        expect(acts.get_by_test_id("disabled-action")).to_have_count(4)  # acknowledge, resolve, assign, this is expected
        expect(acts).to_contain_text("Needs the write privilege")
        assert pg.errors == []
        ctx.close()


def test_the_old_anomalies_address_points_to_incidents(browser, dsn, monkeypatch):
    monkeypatch.delenv("CC_ANOMALY", raising=False)
    with serve(dsn, None) as (srv, users):
        ctx, pg = new_page(browser, srv, users["admin"])
        pg.goto("/anomalies")
        expect(pg).to_have_url(__import__("re").compile(r"/incidents/feed$"))  # the old address is the Feed tab of Incidents now
        expect(pg.get_by_test_id("pagetab-feed")).to_have_attribute("aria-selected", "true")
        expect(pg.get_by_test_id("anomalies-to-incidents")).to_contain_text("Incidents")
        pg.get_by_test_id("anomalies-to-incidents").get_by_role("link", name="Incidents").click()
        expect(pg.get_by_test_id("incidents-board")).to_be_visible()
        ctx.close()
