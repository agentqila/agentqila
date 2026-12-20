// Pure helpers and the fetch layer of the widget renderer, against mocks (no backend, no DOM).
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import {
  SERIES, widgetState, isEmptyResult, normalizeResult, queryBody, queryFilter, formatValue, compareLine, pivotRows, pickDashboard,
  dashboardList, gridPlacement, resolveView, readView, writeView, errorReason, tableColumns,
  defaultDashboardId, dashboardBody, layoutBlocks, windowOptions, statView, subRow, windowWords,
} from '../../../ds/widgets.js'

test('SERIES palette equals the account Cost palette', () => {
  const src = readFileSync(fileURLToPath(new URL('../../../pages/account/Cost.jsx', import.meta.url)), 'utf8')
  const m = src.match(/const SERIES = \[([^\]]+)\]/)
  assert.deepEqual(m[1].split(',').map((s) => s.trim().replace(/'/g, '')), SERIES)
})

test('widgetState: error beats everything, empty only for a genuinely empty answer, zero is a value', () => {
  const stat = { kind: 'stat' }
  assert.equal(widgetState(stat, { loading: true, data: null }), 'loading')
  assert.equal(widgetState(stat, { data: { rows: [], error: { code: 'timeout', message: 'm' } } }), 'error')
  assert.equal(widgetState(stat, { data: null, error: 'boom' }), 'error')
  assert.equal(widgetState(stat, { data: { rows: [], error: null } }), 'empty')
  assert.equal(widgetState(stat, { data: { rows: [{ value: 0 }], error: null } }), 'ok')
  assert.equal(widgetState({ kind: 'table' }, { data: { rows: [{ a: 1 }], error: null } }), 'ok')
  assert.equal(isEmptyResult('stat', [{ value: null }]), true)
  assert.match(errorReason({ data: { error: { code: 'timeout', message: 'too slow' } } }), /too slow \(timeout\)/)
})

test('normalizeResult: error payloads and malformed answers are errors, never empty rows', () => {
  assert.equal(normalizeResult({ rows: [], as_of: 'x', error: { code: 'timeout', message: 'slow' } }).error.code, 'timeout')
  assert.equal(normalizeResult({ error: 'plain' }).error.message, 'plain')
  assert.equal(normalizeResult(null).error.code, 'bad_response')
  assert.equal(normalizeResult({ as_of: 'x' }).error.code, 'bad_response')
  const ok = normalizeResult({ rows: [{ value: 1 }], as_of: 'now', error: null })
  assert.equal(ok.error, null)
  assert.equal(ok.asOf, 'now')
  assert.equal(ok.empty, false)
  const e = normalizeResult({ rows: [], empty: true, as_of: 'x', error: null, metric: { value_kind: 'usd' }, previous: [{ key: '', value: 1 }], subs: { failed_runs: { value: null } }, trend: [], ignored_filters: ['agent'] })
  assert.equal(e.empty, true)
  assert.deepEqual(e.ignoredFilters, ['agent'])
  assert.equal(normalizeResult({ error: 'invalid_widget', message: 'metric nope is unknown' }).error.message, 'metric nope is unknown')
  assert.equal(normalizeResult({ error: 'invalid_widget', message: 'm' }).error.code, 'invalid_widget')
})

test('query body carries the spec and only non-empty scope lists', () => {
  assert.deepEqual(queryFilter({ range: '24h', workspace: [], application: ['a'] }), { window: '24h', application: ['a'] })
  assert.deepEqual(queryBody({ id: 'w' }, undefined), { spec: { id: 'w' }, filter: { window: '7d' } })
  assert.deepEqual(queryBody({ id: 'w' }, { range: 'period', agent: ['x'] }, 'cost'), { spec: { id: 'w' }, filter: { window: 'period', agent: ['x'] }, page: 'cost' })
})

test('formatting and compare', () => {
  assert.equal(formatValue(184.2, 'usd'), '$184')
  assert.equal(formatValue(0.5, 'ratio'), '50%')
  assert.equal(formatValue(1, 'ratio'), '100%', 'a ratio is 0..1: 1 is 100 percent, never 1 percent')
  assert.equal(formatValue(null), 'n/a')
  assert.equal(formatValue(1284), '1,284')
  assert.equal(compareLine({ value: 120, previous: 100 }, 'number'), '+20% vs previous (100)')
  assert.equal(compareLine({ value: 5, previous: 0 }, 'number'), '+5 vs previous')
  assert.equal(compareLine({ value: 5 }, 'number'), '')
})

test('pivot, columns, grid placement, dashboard pick', () => {
  const { data, names } = pivotRows([{ t: 1, series: 'a', value: 1 }, { t: 1, series: 'b', value: 2 }, { t: 2, series: 'a', value: 3 }])
  assert.deepEqual(names, ['a', 'b'])
  assert.deepEqual(data, [{ x: 1, a: 1, b: 2 }, { x: 2, a: 3 }])
  assert.deepEqual(tableColumns({}, { rows: [{ id: 'r', run_name: 'x', cost: 1 }] }).map((c) => c.label), ['run name', 'cost'])
  assert.deepEqual(gridPlacement({ pos: { x: 11, y: 1 }, size: { w: 3, h: 2 } }), { gridColumn: '10 / span 3', gridRow: '2 / span 2' })
  const cur = { id: 'curated:overview', read_only: true }
  const mine = { id: 'd1', is_default: true }
  assert.equal(pickDashboard([cur, mine]), mine)
  assert.equal(pickDashboard([cur, { id: 'd2' }]), cur)
  assert.equal(pickDashboard([]), null)
  assert.deepEqual(dashboardList({ dashboards: [1] }), [1])
  assert.deepEqual(dashboardList([2]), [2])
})

test('view choice: flag picks the default only, a remembered choice wins, a blocked store still works', () => {
  assert.equal(resolveView(null, false), 'classic')
  assert.equal(resolveView(null, true), 'dashboard')
  assert.equal(resolveView('classic', true), 'classic')
  assert.equal(resolveView('garbage', true), 'dashboard')
  const mem = new Map()
  const st = { getItem: (k) => mem.get(k) ?? null, setItem: (k, v) => mem.set(k, v) }
  assert.equal(writeView('overview', 'classic', st), true)
  assert.equal(readView('overview', true, st), 'classic')
  assert.equal(readView('cost', true, st), 'dashboard')
  assert.equal(writeView('overview', 'nope', st), false)
  const blocked = { getItem() { throw new Error('denied') }, setItem() { throw new Error('denied') } }
  assert.equal(readView('overview', true, blocked), 'dashboard')
  assert.equal(writeView('overview', 'classic', blocked), false)
})

test('fetch layer: HTTP errors, network failures and timeouts become error results, never throw or empty', async () => {
  const g = globalThis
  g.localStorage = g.localStorage || { getItem: () => null }
  const { queryWidget, fetchDashboards } = await import('../../../ds/widgetsApi.js')
  const res = (status, body) => ({ ok: status < 400, status, json: async () => body })
  const ok = await queryWidget({ id: 'w' }, { range: '7d' }, { fetcher: async (p, o) => { assert.equal(p, '/api/widgets/query'); assert.equal(o.method, 'POST'); assert.deepEqual(JSON.parse(o.body).filter, { window: '7d' }); return res(200, { rows: [{ value: 1 }], as_of: 't', error: null }) } })
  assert.equal(ok.error, null)
  assert.equal(ok.rows.length, 1)
  const tmo = await queryWidget({ id: 'w' }, {}, { fetcher: async () => res(200, { rows: [], as_of: null, error: { code: 'timeout', message: 'stopped' } }) })
  assert.equal(tmo.error.code, 'timeout')
  const http = await queryWidget({ id: 'w' }, {}, { fetcher: async () => res(500, { detail: 'db down' }) })
  assert.equal(http.error.code, 'http_500')
  assert.match(http.error.message, /db down/)
  const net = await queryWidget({ id: 'w' }, {}, { fetcher: async () => { throw new Error('offline') } })
  assert.equal(net.error.code, 'network')
  const slow = await queryWidget({ id: 'w' }, {}, { timeoutMs: 20, fetcher: (p, o) => new Promise((_, rej) => o.signal.addEventListener('abort', () => rej(new Error('aborted')))) })
  assert.equal(slow.error.code, 'timeout')
  const list = await fetchDashboards('overview', async (p) => { assert.equal(p, '/api/dashboards?page=overview'); return res(200, { dashboards: [{ id: 'curated:overview' }] }) })
  assert.equal(list.length, 1)
  await assert.rejects(() => fetchDashboards('cost', async () => res(403, { detail: 'no access' })), /no access/)
})

test('final API shapes: list default, dashboard body, layout blocks, windows, stat parts, server empty', () => {
  assert.equal(defaultDashboardId({ page: 'cost', dashboards: [{ id: 'curated:cost' }, { id: 'd1' }], default: 'd1' }), 'd1')
  assert.equal(defaultDashboardId({ dashboards: [{ id: 'curated:cost', read_only: true }, { id: 'd2' }] }), 'curated:cost')
  assert.equal(defaultDashboardId({ dashboards: [] }), '')
  const d = { id: 'curated:overview', spec: { regions: [{ id: 'tiles', testid: 'overview-tiles', collapsible: true }], widgets: [
    { id: 'a', kind: 'panel', pos: { x: 0, y: 0 } }, { id: 'b', kind: 'stat', region: 'tiles', pos: { x: 3, y: 4 } }, { id: 'c', kind: 'stat', region: 'tiles', pos: { x: 0, y: 4 } }, { id: 'e', kind: 'panel', pos: { x: 0, y: 9 } }, { id: 'f', kind: 'panel', pos: { x: 0, y: 11 } }] } }
  assert.equal(dashboardBody(d), d.spec)
  const blocks = layoutBlocks(d)
  assert.deepEqual(blocks.map((b) => (b.region ? b.region.id : b.widgets.map((w) => w.id).join('+'))), ['a+e+f', 'tiles'], 'loose widgets that follow each other share a grid; a region not anchored goes last, its widgets together')
  const ov = layoutBlocks({ curated_key: 'overview', spec: { regions: [{ id: 'tiles', anchor: 'running_now' }], widgets: [{ id: 'needs_attention', pos: { y: 1 } }, { id: 'running_now', pos: { y: 4 } }, { id: 'path_split', pos: { y: 7 } }, { id: 't1', region: 'tiles', pos: { y: 0 } }] } })
  assert.deepEqual(ov.map((x) => (x.region ? x.region.id : x.widgets.map((w) => w.id).join('+'))), ['needs_attention+running_now', 'tiles', 'path_split'], 'a region whose anchor names Running now sits right after it (the order is data from the core, not a frontend map)')
  assert.deepEqual(blocks[1].widgets.map((w) => w.id), ['c', 'b'])
  assert.deepEqual(windowOptions({ windows: ['24h', '7d', '30d', '90d', 'period'] }, ['24h', '7d', '30d']).map((w) => w.id), ['24h', '7d', '30d'])
  assert.deepEqual(windowOptions({ windows: ['24h', 'period'] }).map((w) => w.label), ['24h', 'This month'])
  assert.deepEqual(windowOptions(null).map((w) => w.id), ['24h', '7d', '30d'])
  // the final schema: windows are {id, label}; the server's label is shown and the id is what a filter sends
  const final = { windows: [{ id: '24h', label: 'Last 24 hours' }, { id: '7d', label: 'Last 7 days' }, { id: 'period', label: 'This month' }] }
  assert.deepEqual(windowOptions(final), [{ id: '24h', label: 'Last 24 hours' }, { id: '7d', label: 'Last 7 days' }, { id: 'period', label: 'This month' }])
  assert.deepEqual(windowOptions(final, ['7d']).map((w) => w.id), ['7d'])
  const v = statView({ metric: 'runs' }, { rows: [{ key: '', value: 12 }], previous: [{ key: '', value: 10 }], trend: [{ key: 'a', value: 1 }, { key: 'b', value: 2 }], subs: { failed_runs: { value: null, label: 'failed runs', value_kind: 'number' } }, metric: { value_kind: 'number', label: 'runs', tooltip: 't' } }, null)
  assert.equal(v.value, 12); assert.equal(v.previous, 10); assert.deepEqual(v.trend, [1, 2]); assert.equal(v.subs[0].value, null)
  assert.equal(widgetState({ kind: 'stat' }, { data: { rows: [{ value: 3 }], empty: true, error: null } }), 'empty', 'the server says the query found nothing')
  assert.deepEqual(pivotRows([{ key: '2026-11-19', value: 1, series: 'a' }, { key: '2026-11-20', value: 2, series: 'a' }]).data, [{ x: '2026-11-19', a: 1 }, { x: '2026-11-20', a: 2 }])
})

test('workspace header: shared mode on an org-level page names the first workspace; local mode and workspace pages add nothing', async () => {
  globalThis.localStorage = globalThis.localStorage || { getItem: () => null, setItem() {} }
  const { workspaceHeaders } = await import('../../../ds/widgetsApi.js')
  assert.deepEqual(workspaceHeaders({ catalogContext: { mode: 'shared' }, workspaces: [{ id: 'ws_a' }, { id: 'ws_b' }] }), { 'X-CC-Workspace': 'ws_a' })
  assert.deepEqual(workspaceHeaders({ catalogContext: { mode: 'local' }, workspaces: [{ id: 'ws_a' }] }), {})
  assert.deepEqual(workspaceHeaders({ catalogContext: { mode: 'shared' }, workspaces: null }), {})
})

test('sub-line rows: the figure in the metric kind, share of the tile number, change against the previous window, no data is never 0', () => {
  const w7 = { since: '2026-11-13T00:00:00Z', until: '2026-11-20T00:00:00Z' }
  assert.equal(windowWords(w7), '7 days'); assert.equal(windowWords({ since: '2026-11-19T00:00:00Z', until: '2026-11-20T00:00:00Z' }), '24 hours'); assert.equal(windowWords(null), 'window')
  assert.deepEqual(subRow({ label: 'failed runs', value: 2, kind: 'number', share: 0.67, previous: 1 }, w7), { label: 'failed runs', value: '2 (67%)', note: '+1 vs the previous 7 days' })
  assert.deepEqual(subRow({ label: 'cache savings', value: 1.5, kind: 'usd' }, w7), { label: 'cache savings', value: '$1.50' })
  assert.deepEqual(subRow({ label: 'share', value: 0.25, kind: 'ratio' }, w7), { label: 'share', value: '25%' })
  assert.deepEqual(subRow({ label: 'x', value: null, kind: 'number', share: 0.5 }, w7), { label: 'x', value: 'no data' })
  assert.equal(subRow({ label: 'q', value: 485, kind: 'number', unit: 'event', share: 23.3 }, w7, 'usd').value, '485', 'a share of a figure in another unit is no share (requests against dollars)')
  assert.equal(subRow({ label: 'f', value: 17, kind: 'number', unit: 'root_run', share: 0.27 }, w7, 'root_run').value, '17 (27%)')
  assert.equal(subRow({ label: 'x', value: 3, kind: 'number', previous: 3 }, null).note, 'same as the previous window')
})
