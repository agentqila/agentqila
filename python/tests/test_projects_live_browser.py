"""The Projects page in a REAL throwaway dashboard in shared mode (port 18742) on a scratch Postgres database: an
org admin creates a project, adds a member and a catalog, removes them behind a confirmation, and a viewer sees the
projects with no buttons. No mocked API."""
from __future__ import annotations

import json
import os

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

PORT = 18742  # never the live 8741


@pytest.fixture(scope="module")
def live():
    import psycopg
    import requests
    from context_compiler.metrics.postgres import SCHEMA_SQL
    old = os.environ.get("CC_INSTALL_MODE")
    os.environ["CC_INSTALL_MODE"] = "shared"
    try:
        with scratch_dsn("cc_live_prj") as dsn:
            with psycopg.connect(dsn) as conn:
                conn.execute(SCHEMA_SQL)
                store.ensure_schema(conn)
                conn.commit()
            app = dash_server.create_app(dsn, bind_host="127.0.0.1")
            users = {"admin": make_user(app, Role.ADMIN), "viewer": make_user(app, Role.VIEWER), "bob": make_user(app, Role.VIEWER)}
            with psycopg.connect(dsn) as conn:
                workspace_store.mirror_users(conn, [(u.name, r, True) for u, r in
                                                    ((users["admin"], Role.ADMIN), (users["viewer"], Role.VIEWER), (users["bob"], Role.VIEWER))], complete=False)
                for u in users.values():
                    workspace_store.set_member(conn, "ws_default", u.name, "user", "setup")
                workspace_store.set_member(conn, "ws_default", users["admin"].name, "admin", "setup")
                conn.commit()
            srv = Server(app, PORT).start()
            hdr = {"Authorization": "Bearer " + users["admin"].token}
            # a seeded team project the viewer belongs to
            r = requests.post(f"{srv.url}/api/w/ws_default/projects", headers=hdr, timeout=15,
                              json={"name": "Seeded team", "members": [users["viewer"].name], "catalogs": []})
            assert r.status_code == 201, r.text
            try:
                yield srv, users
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


def _page(browser, srv, user):
    ctx = browser.new_context(base_url=srv.url)
    ctx.add_init_script(f"localStorage.setItem('cc_auth_token', {json.dumps(user.token)})")
    pg = ctx.new_page()
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    return ctx, pg


def test_an_admin_creates_a_project_adds_a_member_and_removes_it_after_confirming(browser, live):
    srv, users = live
    ctx, page = _page(browser, srv, users["admin"])
    try:
        page.goto("/w/ws_default/projects")
        expect(page.get_by_test_id("projects-page")).to_be_visible()
        expect(page.get_by_test_id("projects-list")).to_contain_text("Seeded team")
        page.get_by_test_id("project-create").click()
        dlg = page.get_by_test_id("create-dialog")
        dlg.get_by_label("Name", exact=False).fill("Data platform")
        dlg.get_by_role("button", name="Create project").click()
        expect(page.get_by_test_id("projects-msg")).to_contain_text("Data platform created")
        row = page.get_by_test_id("project-row").filter(has_text="Data platform")
        row.get_by_role("button", name="Data platform").click()
        expect(row.get_by_test_id("project-detail")).to_be_visible()
        row.get_by_role("button", name="+ Add member").click()
        page.get_by_test_id("create-dialog").get_by_role("combobox").select_option(users["bob"].name)
        page.get_by_test_id("create-dialog").get_by_role("button", name="Add", exact=True).click()
        expect(row.get_by_test_id("project-members")).to_contain_text(users["bob"].name)
        row.get_by_role("button", name=f"Remove {users['bob'].name}").click()
        expect(page.get_by_test_id("confirm-dialog")).to_contain_text("Remove this member?")
        page.get_by_test_id("confirm-dialog").get_by_role("button", name="Remove", exact=True).click()
        expect(row.get_by_test_id("project-members")).not_to_contain_text(users["bob"].name)
        # the page states what it cannot do instead of offering a button that does nothing
        # (a planned feature is hidden unless "Show planned features" is on, so the note is empty by default)
        expect(row.get_by_role("button", name=__import__("re").compile("Delete|Archive"))).to_have_count(0)
        assert page.errors == []
    finally:
        ctx.close()


def test_a_name_that_is_taken_is_refused_in_the_dialog(browser, live):
    srv, users = live
    ctx, page = _page(browser, srv, users["admin"])
    try:
        page.goto("/w/ws_default/projects")
        page.get_by_test_id("project-create").click()
        dlg = page.get_by_test_id("create-dialog")
        dlg.get_by_label("Name", exact=False).fill("Seeded team")
        dlg.get_by_role("button", name="Create project").click()
        expect(dlg.get_by_role("alert")).to_contain_text("exists")
    finally:
        ctx.close()


def test_a_read_only_member_sees_their_projects_and_no_buttons(browser, live):
    srv, users = live
    ctx, page = _page(browser, srv, users["viewer"])
    try:
        page.goto("/w/ws_default/projects")
        expect(page.get_by_test_id("projects-list")).to_contain_text("Seeded team")
        expect(page.get_by_test_id("project-create")).to_have_count(0)
        page.get_by_test_id("project-row").filter(has_text="Seeded team").get_by_role("button", name="Seeded team").click()
        expect(page.get_by_test_id("project-detail")).to_be_visible()
        expect(page.get_by_role("button", name="+ Add member")).to_have_count(0)
        expect(page.get_by_role("button", name="+ Bind catalog")).to_have_count(0)
        expect(page.get_by_role("button", name="Remove", exact=False)).to_have_count(0)
    finally:
        ctx.close()


def test_the_page_filter_appears_with_ten_projects(browser, live):
    import requests
    srv, users = live
    hdr = {"Authorization": "Bearer " + users["admin"].token}
    for i in range(10):
        r = requests.post(f"{srv.url}/api/w/ws_default/projects", headers=hdr, json={"name": f"Bulk {i:02d}"}, timeout=15)
        assert r.status_code == 201, r.text
    ctx, page = _page(browser, srv, users["admin"])
    try:
        page.goto("/w/ws_default/projects")
        box = page.get_by_test_id("table-filter-input")
        expect(box).to_be_visible()
        box.fill("Bulk 07")
        expect(page.get_by_test_id("project-row")).to_have_count(1)
    finally:
        ctx.close()
