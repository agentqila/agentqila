"""Browser check of "This is expected", "Expectations in force" and Assign on the Incidents page (I-5) against a REAL
throwaway dashboard (port 18797) on a scratch Postgres database (never the live 8741 / 8760 or the live database):
the dialog with its plain-words preview and the 30-day default, the confirmation, the review list with its expiry
warning, suppressed detections and the "exceeds expectation" badge, revoke behind a confirmation with a required reason,
the typed confirmation when the preview cannot be computed, assign with the owner filter, the escalation badge and a
viewer's disabled buttons."""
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
if 3 not in list(getattr(core, "baseline_contract", lambda: [])()):
    pytest.skip("core built before the expectations contract", allow_module_level=True)

PORT = 18797  # a throwaway dashboard: never the live 8741
H = 3600
NOW = int(time.time())
HISTORY = """
insert into cc_llm_usage (created_at, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, latency_ms)
select now() - h * interval '1 hour', 1000, 9000, 100, 500, 800 from generate_series(0, 10 * 24) h
"""


def an(series, start, observed=0.38, **kw):
    return {"series": series, "scope": "all", "window_start": start, "window_end": start + H, "observed": observed,
            "baseline": 0.04, "mad": 0.01, "robust_z": 9.5, "index": 1, **kw}


@pytest.fixture(scope="module")
def dsn():
    import psycopg
    with scratch_dsn("cc_exp_ui") as d:
        apply_schemas(d)
        with psycopg.connect(d) as c:
            c.execute(HISTORY)
            c.commit()
            st.record_anomalies(c, [an("cache_miss_rate", NOW - 5 * H), an("tool_error_rate", NOW - 40 * H, observed=0.5)], NOW)
        yield d


@contextlib.contextmanager
def serve(dsn):
    import psycopg
    app = dash_server.create_app(dsn, bind_host="127.0.0.1")
    users = {"admin": make_user(app, Role.ADMIN), "viewer": make_user(app, Role.VIEWER)}
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO cc_principals (principal_id, kind, display_name) VALUES ('ana', 'user', 'Ana'), "
                  "('grp_ops', 'group', 'Ops') ON CONFLICT DO NOTHING")
        c.commit()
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
    ctx = browser.new_context(base_url=srv.url, viewport={"width": 1400, "height": 1100})
    ctx.add_init_script(f"localStorage.setItem('cc_auth_token', {json.dumps(user.token)})")
    pg = ctx.new_page()
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    return ctx, pg


def explain(pg, text):
    pg.get_by_test_id("incident-row").filter(has_text=text).get_by_role("button", name="Explain").click()
    return pg.get_by_test_id("incident-explain")


def test_mark_expected_review_exceeds_revoke_assign_escalation(browser, dsn, monkeypatch):
    import psycopg
    monkeypatch.setenv("CC_ANOMALY", "on")
    with serve(dsn) as (srv, users):
        ctx, pg = new_page(browser, srv, users["admin"])
        pg.goto("/incidents")
        expect(pg.get_by_test_id("expectations-none")).to_contain_text("Nothing is being ignored")
        # --- mark expected: the dialog, the preview, the defaults
        ex = explain(pg, "Cache-miss rate")
        ex.get_by_test_id("expect-button").click()
        dlg = pg.get_by_test_id("expect-dialog")
        expect(dlg.get_by_test_id("expect-scope")).to_contain_text("Cache-miss rate")
        expect(dlg.get_by_test_id("expect-scope")).to_contain_text("all traffic")
        expect(dlg.get_by_test_id("expect-scope")).to_contain_text("up to 57.0%")  # 1.5 x the 38.0% seen
        expect(dlg.get_by_label("Expires after")).to_have_value("30")  # the default
        expect(dlg.get_by_test_id("expect-preview-text")).to_contain_text("Would have suppressed", timeout=15000)
        expect(dlg.get_by_test_id("expect-preview-text")).to_contain_text("last 30 days")
        expect(dlg.get_by_test_id("expect-review")).to_be_disabled()  # no reason yet
        dlg.get_by_label("Expires after").select_option("180")
        expect(dlg.get_by_label("Expires after")).to_have_value("180")
        dlg.get_by_label("Expires after").select_option("30")
        dlg.get_by_label("Only on certain days and hours (UTC)").check() if False else dlg.get_by_text("Only on certain days and hours (UTC)").click()
        expect(dlg.get_by_test_id("expect-window")).to_be_visible()
        dlg.get_by_label("Monday").check()
        dlg.get_by_text("Any time").click()
        expect(dlg.get_by_test_id("expect-window")).to_have_count(0)
        dlg.get_by_label("Why is this expected?").fill("load test of the new agent until Friday")
        expect(dlg.get_by_test_id("expect-review")).to_be_enabled()
        pg.screenshot(path=str(__import__("pathlib").Path(__import__("os").environ.get("TEMP", ".")) / "expect-dialog.png"))
        dlg.get_by_test_id("expect-review").click()
        conf = pg.get_by_test_id("expect-confirm")
        expect(conf).to_contain_text("kept out of the incident list")
        expect(conf).to_contain_text("any time")
        expect(conf).to_contain_text("for 30 days")
        expect(conf).to_contain_text("load test of the new agent until Friday")
        pg.get_by_test_id("confirm-dialog").get_by_role("button", name="Mark as expected").click()
        expect(pg.get_by_test_id("confirm-dialog")).to_have_count(0)
        # --- the review list
        row = pg.get_by_test_id("expectation-row")
        expect(row).to_have_count(1)
        expect(row).to_contain_text("Cache-miss rate")
        expect(row).to_contain_text("expires in 30 days")
        expect(row).to_contain_text("load test of the new agent until Friday")
        expect(row).to_contain_text("has not matched anything yet")
        expect(pg.get_by_test_id("expectations-review-warning")).to_have_count(0)
        expect(pg.get_by_role("button", name="Resolved (1)")).to_be_visible()  # the incident it was made from
        # --- a detection inside the band is stored suppressed; one beyond it opens an incident marked exceeds
        with psycopg.connect(dsn) as c:
            assert st.record_anomalies(c, [an("cache_miss_rate", NOW - 3 * H, observed=0.5)], NOW) == []
            assert [n["kind"] for n in st.record_anomalies(c, [an("cache_miss_rate", NOW - 1 * H, observed=0.9)], NOW)] == ["reopened"]  # beyond the band: the incident reopens
        pg.reload()
        expect(pg.get_by_test_id("incident-row").filter(has_text="Cache-miss rate").filter(has_text="Exceeds expectation")).to_have_count(1)
        expect(pg.get_by_test_id("incident-row")).to_have_count(2)
        expect(pg.get_by_test_id("expectation-row")).to_contain_text("1 detection in 1 incident")
        expect(pg.get_by_test_id("expectation-row")).to_contain_text("1 opened an incident")
        pg.get_by_role("tab", name="Detections").click()
        expect(pg.get_by_test_id("detection-state").filter(has_text="Suppressed by expectation")).to_have_count(1)
        expect(pg.get_by_test_id("detection-state").filter(has_text="Exceeds expectation")).to_have_count(1)
        pg.get_by_role("tab", name="Incidents").click()
        # --- the expiry warning appears for review before it lapses
        with psycopg.connect(dsn) as c:
            c.execute("UPDATE cc_run_expectations SET expires_at = NOW() + interval '3 days'")
            c.commit()
        pg.reload()
        expect(pg.get_by_test_id("expectations-review-warning")).to_contain_text("lapse")
        expect(pg.get_by_test_id("expectation-row")).to_contain_text("expires in 3 days")
        # --- revoke: a reason is required, then the row goes
        pg.get_by_test_id("expectation-row").get_by_role("button", name="Revoke").click()
        pg.get_by_test_id("confirm-dialog").get_by_role("button", name="Revoke").click()
        expect(pg.get_by_test_id("confirm-dialog")).to_contain_text("reason is required")
        pg.get_by_test_id("confirm-dialog").get_by_label("Reason").fill("the load test was cancelled")
        pg.get_by_test_id("confirm-dialog").get_by_role("button", name="Revoke").click()
        expect(pg.get_by_test_id("confirm-dialog")).to_have_count(0)
        expect(pg.get_by_test_id("expectations-none")).to_be_visible()
        # --- a preview that cannot be computed needs the typed confirmation
        ex = explain(pg, "Tool error rate")
        ex.get_by_test_id("expect-button").click()
        dlg = pg.get_by_test_id("expect-dialog")
        dlg.get_by_label("Why is this expected?").fill("a known flaky tool")
        expect(dlg.get_by_test_id("expect-preview")).to_have_attribute("data-kind", "unavailable", timeout=15000)
        expect(dlg.get_by_test_id("expect-preview").get_by_test_id("no-data")).to_be_visible()
        expect(dlg.get_by_test_id("expect-review")).to_be_disabled()
        dlg.get_by_label("Typed confirmation").fill("EXPECTED")
        expect(dlg.get_by_test_id("expect-review")).to_be_enabled()
        dlg.get_by_role("button", name="Cancel").click()
        # --- assign, and the owner filters
        ex = pg.get_by_test_id("incident-explain")
        expect(ex.get_by_test_id("explain-owner-name")).to_have_text("unassigned")
        ex.get_by_test_id("assign-button").click()
        dlg = pg.get_by_test_id("assign-dialog")
        dlg.get_by_label("Owner").select_option(label="Ana")
        pg.get_by_test_id("confirm-dialog").get_by_role("button", name="Assign").click()
        expect(pg.get_by_test_id("explain-owner-name")).to_have_text("Ana", timeout=15000)
        expect(pg.get_by_test_id("incident-row").filter(has_text="Tool error rate").get_by_test_id("incident-owner")).to_have_text("Ana")
        expect(pg.get_by_test_id("explain-events")).to_contain_text("Owner changed")
        pg.get_by_test_id("owner-filter").get_by_role("button", name="Unassigned").click()
        expect(pg.get_by_test_id("incident-row")).to_have_count(1)
        expect(pg.get_by_test_id("incident-row")).to_contain_text("Cache-miss rate")
        pg.get_by_test_id("owner-filter").get_by_role("button", name="Assigned to me").click()
        expect(pg.get_by_test_id("incidents-empty")).to_contain_text("No incident matches this filter")
        pg.get_by_test_id("owner-filter").get_by_role("button", name="All", exact=True).click()
        row = pg.get_by_test_id("incident-row").filter(has_text="Cache-miss rate")
        row.get_by_role("button", name="Explain").click()
        pg.get_by_test_id("incident-explain").get_by_test_id("assign-button").click()
        pg.get_by_test_id("assign-dialog").get_by_label("Owner").select_option(label="Ops")
        pg.get_by_test_id("confirm-dialog").get_by_role("button", name="Assign").click()
        expect(pg.get_by_test_id("explain-owner-name")).to_have_text("Ops (group)", timeout=15000)
        # --- escalation: open and unacknowledged for too long
        with psycopg.connect(dsn) as c:
            c.execute("UPDATE cc_incidents SET created_at = NOW() - interval '30 hours' WHERE status = 'open'")
            c.commit()
            # the reopened incident is measured from its reopening (just now), so only the old one escalates
            assert [n["title"][:10] for n in st.escalate_unacknowledged(c, NOW, 24)] == ["Tool error"]
        pg.reload()
        expect(pg.get_by_test_id("incident-row").filter(has_text="Escalated")).to_have_count(1)
        expect(pg.get_by_test_id("incident-row").filter(has_text="Tool error rate").filter(has_text="Escalated")).to_have_count(1)
        assert pg.errors == []
        ctx.close()
        # --- a viewer sees disabled buttons with the reason
        ctx, pg = new_page(browser, srv, users["viewer"])
        pg.goto("/incidents")
        ex = explain(pg, "Tool error rate")
        acts = pg.get_by_test_id("incident-actions")
        expect(acts.get_by_test_id("disabled-action")).to_have_count(4)  # acknowledge, resolve, assign, this is expected
        expect(acts).to_contain_text("Needs the configuration privilege")
        expect(pg.get_by_test_id("expectations-table")).to_have_count(0)
        assert pg.errors == []
        ctx.close()
