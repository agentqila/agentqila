"""C4 in a real browser against a REAL throwaway dashboard (port 18801, local mode) on a scratch Postgres database:
the Overview is read from the hourly rollup (+ live tail) and shows its 'as of' marker; with no rollup the same page
loads from the raw rows and shows no marker."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import pytest

from _dash import make_user
from _live_dash import Server
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler.dashboard import server as dash_server
from context_compiler.dashboard.auth import Role

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = [pytest.mark.browser, requires_postgres]

PORT = 18801  # never the live 8741


@pytest.fixture(scope="module")
def live():
    import psycopg
    from test_trace_rollup_pg import _schema, _seed
    from context_compiler.dashboard import rollup
    os.environ.pop("CC_INSTALL_MODE", None)
    with scratch_dsn("cc_live_roll") as dsn:
        _schema(dsn)
        now = datetime.now(timezone.utc)
        with psycopg.connect(dsn) as conn:
            _seed(conn, now, hours=40)
        app = dash_server.create_app(dsn, bind_host="127.0.0.1")
        admin = make_user(app, Role.ADMIN)
        srv = Server(app, PORT).start()
        try:
            yield srv, admin, dsn, now, app
        finally:
            srv.stop()


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def _page(browser, live):
    srv, admin, _, _, _ = live
    ctx = browser.new_context(base_url=srv.url)
    ctx.add_init_script(f"localStorage.setItem('cc_auth_token', {json.dumps(admin.token)})")
    pg = ctx.new_page()
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    return ctx, pg


def test_overview_without_a_rollup_has_no_marker_then_with_one_shows_as_of(browser, live):
    import psycopg
    from context_compiler.dashboard import rollup
    _, _, dsn, now, app = live
    ctx, pg = _page(browser, live)
    try:
        pg.goto("/")
        expect(pg.get_by_role("heading", name="Overview")).to_be_visible(timeout=20000)
        expect(pg.get_by_test_id("as-of")).to_have_count(0)
        with psycopg.connect(dsn) as conn:
            rollup.backfill(conn, now=now)
        app.state.read_cache.invalidate()  # the 15 s cached answer was read before the rollup existed
        pg.reload()
        marker = pg.get_by_test_id("as-of")
        expect(marker).to_be_visible(timeout=20000)
        expect(marker).to_contain_text("as of")
        assert pg.errors == []
    finally:
        ctx.close()
