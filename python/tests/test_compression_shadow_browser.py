"""Browser check of "What compression would save" on the Compression page against a REAL throwaway dashboard (port 18798)
on a scratch Postgres database (never the live 8741 / 8760 or the live database): the off state with no rows, the
collecting state with a few blocks, and the table with seeded rows (counts, cache cold and warm cost, the recall
column, the evidence column, "not enough data", the honest not-recorded notes)."""
from __future__ import annotations

import contextlib
import json
import time

import pytest

from _dash import make_user
from _live_dash import Server, apply_schemas
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler.dashboard import server as dash_server
from context_compiler.dashboard.auth import Role
from context_compiler.metrics import postgres as pgm

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = [pytest.mark.browser, requires_postgres]

PORT = 18798  # a throwaway dashboard: never the live 8741
HOUR = int(time.time()) // 3600 * 3600


def row(sub, tech, state="cold", **kw):
    base = {k: 0 for k in pgm._SHADOW_COUNTS}
    base.update(workspace_id="", hour=HOUR, sub_kind=sub, technique=tech, cache_state=state, **kw)
    return base


SEED = [
    row("_all", "_requests", blocks=120), row("_all", "_skipped_budget", blocks=7),
    row("json_records", "_seen", blocks=60, bytes_in=240000, tokens_in=60000),
    row("json_records", "json_toon", blocks=40, blocks_saved=40, bytes_in=160000, bytes_save=80000, tokens_in=40000, tokens_save=20000, usd_save_micro=75000),
    row("json_records", "json_toon", "warm", blocks=20, blocks_saved=20, bytes_in=80000, bytes_save=40000, tokens_in=20000,
        tokens_save=10000, usd_save_micro=-12000, rewrite_prefix_tokens=400000),
    row("json_records", "bm25_select", blocks=60, blocks_saved=60, bytes_in=240000, bytes_save=220000, tokens_in=60000, tokens_save=55000,
        usd_save_micro=90000, recall_n=60, recall_sum_milli=33000, recall_lt80=40, recall_b2=20, recall_b4=20, recall_b9=20),
    row("text", "_seen", blocks=8, bytes_in=40000, tokens_in=10000),
    row("text", "bm25_select", blocks=8, blocks_saved=8, bytes_in=40000, bytes_save=30000, tokens_in=10000, tokens_save=7500,
        recall_n=8, recall_sum_milli=7600, recall_lt80=0, recall_b9=8),
]


@contextlib.contextmanager
def serve(dsn):
    app = dash_server.create_app(dsn, bind_host="127.0.0.1")
    user = make_user(app, Role.ADMIN)
    srv = Server(app, PORT).start()
    try:
        yield srv, user
    finally:
        srv.stop()


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def new_page(browser, srv, user):
    ctx = browser.new_context(base_url=srv.url, viewport={"width": 1500, "height": 1200})
    ctx.add_init_script(f"localStorage.setItem('cc_auth_token', {json.dumps(user.token)})")
    pg = ctx.new_page()
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    return ctx, pg


def test_off_collecting_and_the_table(browser):
    import psycopg
    with scratch_dsn("cc_shadow_ui") as dsn:
        apply_schemas(dsn)
        with serve(dsn) as (srv, user):
            ctx, pg = new_page(browser, srv, user)
            pg.goto("/compression")
            sec = pg.get_by_test_id("comp-shadow")
            expect(sec).to_be_visible(timeout=20000)
            expect(pg.get_by_test_id("comp-shadow-off")).to_contain_text("The recorder is off by default")
            expect(pg.get_by_test_id("comp-shadow-off")).to_contain_text("CC_COMPRESSION_SHADOW=sample")
            expect(pg.get_by_test_id("comp-shadow-table")).to_have_count(0)
            # a few blocks: collecting
            with psycopg.connect(dsn) as c:
                c.execute(pgm.UPSERT_COMPRESSION_SHADOW_SQL, row("text", "_seen", blocks=4, bytes_in=8000))
                c.execute(pgm.UPSERT_COMPRESSION_SHADOW_SQL, row("text", "bm25_select", blocks=4, bytes_in=8000, bytes_save=3000))
                c.commit()
            time.sleep(16)  # the 15 s server cache
            pg.reload()
            expect(pg.get_by_test_id("comp-shadow-collecting")).to_contain_text("Collecting: 4 blocks", timeout=20000)
            expect(pg.get_by_test_id("comp-shadow-row").first).to_have_attribute("data-enough", "0")
            expect(sec).to_contain_text("not enough data")
            # a real picture
            with psycopg.connect(dsn) as c:
                for r in SEED:
                    c.execute(pgm.UPSERT_COMPRESSION_SHADOW_SQL, r)
                c.commit()
            time.sleep(16)
            pg.reload()
            expect(pg.get_by_test_id("comp-shadow-summary")).to_contain_text("120 requests", timeout=20000)
            expect(pg.get_by_test_id("comp-shadow-summary")).to_contain_text("not analysed: skipped budget 7")
            rows = pg.get_by_test_id("comp-shadow-row")
            toon = rows.filter(has_text="JSON records").filter(has_text="JSON to TOON")
            expect(toon).to_contain_text("50% of 240.0 kB")  # 120000 of 240000
            expect(toon).to_contain_text("$0.075")  # cold
            expect(toon).to_contain_text("-$0.012")  # warm: a cut inside the cached prefix costs
            expect(toon).to_contain_text("safe; default always on")
            bm = rows.filter(has_text="JSON records").filter(has_text="BM25 selection")
            expect(bm).to_contain_text("55% kept")
            expect(bm).to_contain_text("66.7% of blocks below 80%")
            expect(bm).to_contain_text("lost answers; default never")
            prose = rows.filter(has_text="Prose")
            expect(prose).to_contain_text("not enough data")  # 8 blocks
            expect(sec).to_contain_text("not measured here")
            expect(sec).to_contain_text("not recorded")
            expect(sec).not_to_contain_text("went wrong")
            sec.scroll_into_view_if_needed()
            sec.screenshot(path=str(__import__("pathlib").Path(__import__("os").environ.get("TEMP", ".")) / "shadow-section.png"))
            assert pg.errors == [], pg.errors
            ctx.close()
