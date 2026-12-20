"""Regression tests against the built dashboard, intercepted API only: no real network or writes.

Build first: cd dashboard && npx vite build --outDir ../.tmp/enterprise-ux-build
"""
import json
import os
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

sync_api = pytest.importorskip('playwright.sync_api')
from test_console_walkthrough_browser import WalkApi, FIXTURE, _open, RUN  # noqa: E402
import test_shell_browser as shell  # noqa: E402

pytestmark = pytest.mark.browser


class ReviewApi(WalkApi):
    def __init__(self):
        super().__init__(json.loads(FIXTURE.read_text()))
        self.validations = []
        self.ops_reads = 0
        self.hold_client = None
        self.pending_ops = []
        self.writes = []
        self.protection_saves = []

    def handle(self, route, request):
        u = urlparse(request.url)
        q = parse_qs(u.query)
        if u.path == '/api/settings/protection' and request.method == 'PUT':
            self.protection_saves.append(route)
            return
        if u.path == '/api/connect/upstreams/validate':
            self.validations.append(route)
            if len(self.validations) == 1:
                return
            return self._reply(route, {'ok': False, 'issues': [{'code': 'bad_base', 'index': 0}]})
        if u.path == '/api/runs/ops':
            self.ops_reads += 1
            client = q.get('clients', ['claude_code'])[0]
            if client == self.hold_client:
                self.pending_ops.append(route)
                return
            return self._reply(route, {'view': q.get('view', ['needs-me'])[0],
                'counts': {'all': 1, 'needs-me': 1, 'stalled': 0, 'waiting': 0},
                'rows': [{'run_id': RUN, 'client': client, 'state': 'waiting_user', 'basis': 'observed',
                          'age_s': self.ops_reads * 15}]})
        if u.path == '/api/runs':
            candidates = [v for k, v in self.answers.items() if k.startswith('GET /api/runs?') and '@ws_fin' in k]
            body = next((v[1] for v in candidates if v[1].get('runs')), {'runs': []})
            return self._reply(route, {**body, 'pagination': {'has_more': False}})
        if u.path == '/api/runs/stale':
            return self._reply(route, self.answers['GET /api/runs/stale?minutes=5 @ws_fin'][1])
        if request.method not in ('GET', 'HEAD'):
            self.writes.append(u.path)
            return self._reply(route, {'error': 'unexpected_write'}, 500)
        return super().handle(route, request)

    @staticmethod
    def _reply(route, body, status=200):
        route.fulfill(status=status, content_type='application/json', body=json.dumps(body))


@pytest.fixture
def ui(monkeypatch):
    bundle = Path(os.environ.get('CC_ENTERPRISE_UI_BUNDLE', '.tmp/enterprise-ux-build')).resolve()
    if not (bundle / 'index.html').exists():
        pytest.skip('Build the enterprise UI bundle first')
    monkeypatch.setattr(shell, 'STATIC', bundle)
    with sync_api.sync_playwright() as p:
        browser = p.chromium.launch()
        yield browser
        browser.close()


def test_old_validation_cannot_enable_save_for_invalid_current_draft(ui):
    api = ReviewApi()
    page, errors = _open(ui, api, '/w/ws_fin/connect/routing')
    try:
        page.get_by_test_id('providers-manage').click()
        page.get_by_test_id('upstreams-add').click()
        page.locator('#up-f-id').fill('reviewdraft')
        page.wait_for_timeout(600)
        assert len(api.validations) == 1
        page.locator('#up-f-base').fill('http://127.0.0.1')
        sync_api.expect(page.get_by_test_id('upstreams-validation')).to_contain_text('Not valid')
        api.validations[0].fulfill(status=200, content_type='application/json', body=json.dumps({'ok': True, 'issues': []}))
        page.wait_for_timeout(100)
        sync_api.expect(page.get_by_test_id('upstreams-save')).to_be_disabled()
        sync_api.expect(page.get_by_test_id('upstreams-validation')).to_contain_text('Not valid')
        assert not api.writes and not errors
    finally:
        page.close()


def test_table_saved_view_restores_search_and_exports_visible_page(ui):
    api = ReviewApi()
    page, errors = _open(ui, api, '/account/workspaces')
    try:
        table = page.get_by_test_id('workspaces-table')
        search = table.get_by_role('textbox', name='Search workspaces\u2026')
        search.fill('Finance')
        sync_api.expect(table.locator('tbody')).to_contain_text('Finance')
        assert 'table.workspaces-table.q=Finance' in page.url
        table.get_by_text('Personal saved views', exact=True).click()
        table.get_by_role('textbox', name='View name').fill('Finance review')
        table.get_by_role('button', name='Save personal view', exact=True).click()
        search.fill('no-such-workspace')
        sync_api.expect(table.locator('tbody')).to_contain_text('No matching rows')
        table.get_by_role('button', name='Finance review', exact=True).click()
        sync_api.expect(search).to_have_value('Finance')
        with page.expect_download() as download:
            table.get_by_role('button', name='Export this page (CSV)', exact=True).click()
        text = Path(download.value.path()).read_text(encoding='utf-8-sig')
        assert 'Finance' in text and 'Support' not in text
        assert not api.writes and not api.unmocked and not errors
    finally:
        page.close()


def test_protection_requires_review_and_keeps_pending_save_visible(ui):
    api = ReviewApi()
    page, errors = _open(ui, api, '/w/ws_fin/settings/general')
    try:
        panel = page.get_by_test_id('protection-settings')
        panel.get_by_role('combobox', name='Privacy mode for this workspace').select_option('sealed')
        panel.get_by_role('button', name='Save protection', exact=True).click()
        dialog = page.get_by_test_id('confirm-dialog')
        sync_api.expect(dialog).to_contain_text('New content is affected')
        assert not api.protection_saves
        dialog.get_by_role('button', name='Save protection', exact=True).click()
        sync_api.expect(dialog.get_by_role('button', name='Cancel', exact=True)).to_be_disabled()
        sync_api.expect(dialog.get_by_role('button', name='Close', exact=True)).to_be_disabled()
        page.keyboard.press('Escape')
        sync_api.expect(dialog).to_be_visible()
        assert len(api.protection_saves) == 1
        api.protection_saves[0].fulfill(status=200, content_type='application/json',
            body=json.dumps(api.answers['GET /api/settings/protection @ws_fin'][1]))
        sync_api.expect(dialog).to_have_count(0)
        assert not api.writes and not errors
    finally:
        page.close()


def test_unsaved_editor_stays_intact_when_navigation_is_cancelled(ui):
    api = ReviewApi()
    page, errors = _open(ui, api, '/w/ws_fin/connect/routing')
    try:
        page.get_by_test_id('providers-manage').click()
        page.get_by_test_id('upstreams-add').click()
        page.locator('#up-f-id').fill('reviewdraft')
        page.locator('#up-f-base').fill('https://api.anthropic.com')
        accept = [False]
        page.on('dialog', lambda dialog: dialog.accept() if accept[0] else dialog.dismiss())
        page.get_by_role('navigation', name='Main').get_by_role('link', name='Runs', exact=True).click()
        sync_api.expect(page.locator('#up-f-base')).to_have_value('https://api.anthropic.com')
        assert '/connect/routing' in page.url
        accept[0] = True
        page.get_by_role('navigation', name='Main').get_by_role('link', name='Runs', exact=True).click()
        sync_api.expect(page.get_by_test_id('ops-queue')).to_be_visible()
        assert not api.writes and not errors
    finally:
        page.close()


def test_ops_refreshes_without_events_and_hides_previous_client(ui):
    api = ReviewApi()
    page, errors = _open(ui, api, '/w/ws_fin/runs?ops=needs-me&client=claude_code')
    try:
        sync_api.expect(page.get_by_test_id('ops-row')).to_have_count(1)
        page.clock.install()
        page.reload()
        sync_api.expect(page.get_by_test_id('ops-row')).to_have_count(1)
        first = api.ops_reads
        page.clock.fast_forward(20000)
        for _ in range(40):
            if api.ops_reads > first:
                break
            page.wait_for_timeout(50)
        sync_api.expect(page.get_by_test_id('ops-queue')).to_contain_text('Refreshes every 15 seconds')
        assert api.ops_reads > first
        api.hold_client = 'codex'
        # Router navigation, not reload: replace the URL through the existing client dropdown.
        page.locator('select').filter(has=page.locator('option[value="claude_code"]')).last.evaluate(
            "el => { const o=document.createElement('option'); o.value='codex';o.text='Codex';el.append(o) }")
        page.locator('select').filter(has=page.locator('option[value="codex"]')).last.select_option('codex')
        sync_api.expect(page.get_by_test_id('ops-row')).to_have_count(0)
        sync_api.expect(page.get_by_test_id('ops-queue')).to_contain_text('Loading run states')
        assert not api.unmocked, api.unmocked
        assert not errors
    finally:
        page.close()
