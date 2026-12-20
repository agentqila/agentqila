// Render tests of the widget renderer from fixtures (no backend): stat / series / bar / table / panel from a spec, the error
// state with a reason and Retry (never blank), the empty state with the capture-register id only, testids from the spec,
// the DashboardGrid, the FilterBar (dropdown options from the schema/scope) and the Dashboard | Classic switch.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../../../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

async function render(body) {
  const dir = mkdtempSync(join(tmpdir(), 'cc-widgets-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { WidgetBody } from ${P('components', 'ds', 'widgets', 'Widget.jsx')}
import { DashboardGrid, FilterBar } from ${P('components', 'ds', 'widgets', 'DashboardView.jsx')}
import ViewSwitch from ${P('components', 'ds', 'widgets', 'ViewSwitch.jsx')}
const R = (el) => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const ok = (rows, extra = {}) => ({ loading: false, revalidating: false, error: '', data: { rows, asOf: '2026-11-20T10:00:00Z', error: null, ...extra } })
${body}
`)
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], maxBuffer: 1 << 26 })
    return JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
  } finally { rmSync(dir, { recursive: true, force: true }) }
}

test('renders_stat_series_bar_table_panel_from_spec', async () => {
  const h = await render(`
const Panel = ({ filter }) => <div data-testid="the-panel">range {filter.range}</div>
const f = { range: '7d' }
const schema = { metrics: [{ key: 'spend', label: 'Spend', kind: 'usd' }, { key: 'runs', label: 'Runs', kind: 'number' }] }
console.log('@@' + JSON.stringify({
  stat: R(<WidgetBody spec={{ id: 'w_1', kind: 'stat', metric: 'spend', testid: 'ov-tile-spend', link: '/cost', compare: 'previous_window' }} filter={f} schema={schema} q={ok([{ key: '', value: 184.2 }], { metric: { value_kind: 'usd', label: 'Spend' }, previous: [{ key: '', value: 150 }], subs: { cache_savings_usd: { value: 12, label: 'in runs', value_kind: 'usd' }, unattributed_calls: { value: null, label: 'unattributed', value_kind: 'number' } }, trend: [{ key: 'a', value: 1 }, { key: 'b', value: 2 }] })} />),
  zero: R(<WidgetBody spec={{ id: 'w_1', kind: 'stat', metric: 'runs', testid: 't' }} filter={f} schema={schema} q={ok([{ key: '', value: 0 }])} />),
  series: R(<WidgetBody spec={{ id: 'w_2', kind: 'series', metric: 'spend', chart_type: 'line', testid: 'ov-trend', title: 'Spend per day' }} filter={f} schema={schema} q={ok([{ key: '2026-11-19', value: 1 }, { key: '2026-11-20', value: 2 }])} />),
  bar: R(<WidgetBody spec={{ id: 'w_3', kind: 'bar', metric: 'spend', chart_type: 'bar', testid: 'cost-by-model' }} filter={f} schema={schema} q={ok([{ key: 'a', value: 3 }, { key: 'b', value: 4 }])} />),
  metricTable: R(<WidgetBody spec={{ id: 'w_7', kind: 'table', metric: 'spend', dimension: 'model', chart_type: 'table', testid: 'cost-by-model-table', title: 'By model' }} filter={f} schema={schema} q={ok([{ key: 'claude-x', value: 12.5 }], { metric: { value_kind: 'usd', label: 'spend' } })} />),
  table: R(<WidgetBody spec={{ id: 'w_4', kind: 'table', source: 'runs', testid: 'ov-top-runs', title: 'Most expensive runs' }} filter={f} q={ok([{ run_id: 'r1', title: 'run-alpha', client: 'claude_code', started_at: '2026-11-20T10:00:00Z', total_cost_usd: 4.2, total_cache_misses: 3 }])} />),
  panel: R(<WidgetBody spec={{ id: 'w_5', kind: 'panel', panel: 'platform_strip', testid: 'ov-platform' }} filter={{ range: '24h' }} panels={{ platform_strip: Panel }} q={null} />),
  badPanel: R(<WidgetBody spec={{ id: 'w_6', kind: 'panel', panel: 'nope', testid: 'ov-nope' }} filter={f} q={null} />),
}))`)
  assert.ok(h.stat.includes('data-testid="ov-tile-spend"') && h.stat.includes('Spend') && h.stat.includes('$184') && h.stat.includes('+22.8% vs previous') && h.stat.includes('in runs') && h.stat.includes('/cost'))
  assert.ok(h.stat.includes('$12') && /unattributed.*no data/s.test(h.stat), 'a sub with nothing recorded says no data, never 0')
  assert.ok(h.stat.includes('data-slot="trend"'))
  assert.ok(h.zero.includes('>0<') && !h.zero.includes('no-data'), 'a real zero is drawn as 0, not as no data')
  assert.ok(h.series.includes('data-widget-kind="series"') && h.series.includes('Spend per day') && h.series.includes('as of'))
  assert.ok(h.bar.includes('data-widget-kind="bar"') && h.bar.includes('data-testid="cost-by-model"'))
  assert.ok(h.table.includes('Most expensive runs') && h.table.includes('run-alpha') && h.table.includes('/runs/r1') && h.table.includes('Cost (lifetime)') && h.table.includes('claude_code') && /3(<!-- -->)? misses/.test(h.table))
  assert.ok(h.metricTable.includes('claude-x') && h.metricTable.includes('$12.5') && h.metricTable.includes('Model'))
  assert.ok(h.panel.includes('data-testid="the-panel"') && /range (<!-- -->)?24h/.test(h.panel) && h.panel.includes('data-testid="ov-platform"'))
  assert.ok(h.badPanel.includes('Panel not available') && h.badPanel.includes('nope'))
})

test('error_payload_shows_error_state_with_retry_never_blank', async () => {
  const h = await render(`
const spec = { id: 'w_1', kind: 'stat', metric: 'spend', testid: 'ov-tile-spend' }
const err = { loading: false, error: '', data: { rows: [], asOf: null, error: { code: 'timeout', message: 'The query took longer than 15 s and was stopped.' } } }
const thrown = { loading: false, data: null, error: 'Not authorized — sign in again.' }
console.log('@@' + JSON.stringify({
  timeout: R(<WidgetBody spec={spec} filter={{ range: '7d' }} q={err} onRetry={() => {}} />),
  thrown: R(<WidgetBody spec={{ ...spec, kind: 'table' }} filter={{ range: '7d' }} q={thrown} onRetry={() => {}} />),
}))`)
  for (const k of ['timeout', 'thrown']) {
    assert.ok(h[k].includes('data-state="error"') && h[k].includes('widget-retry') && h[k].includes('>Retry<'), k)
    assert.ok(!h[k].includes('>0<') && !h[k].includes('no-data'), `${k}: never a zero or "needs data"`)
  }
  assert.ok(h.timeout.includes('longer than 15 s') && h.timeout.includes('(timeout)'))
  assert.ok(h.thrown.includes('Not authorized'))
})

test('empty_result_shows_no_data_with_register_id_only', async () => {
  const h = await render(`
const spec = { id: 'w_1', kind: 'series', metric: 'overhead', testid: 'ov-trend-overhead', no_data: 'overview.overhead-trend' }
console.log('@@' + JSON.stringify({
  empty: R(<WidgetBody spec={spec} filter={{ range: '7d' }} q={ok([])} />),
  nullStat: R(<WidgetBody spec={{ ...spec, kind: 'stat' }} filter={{ range: '7d' }} q={ok([{ value: null }])} />),
  noId: R(<WidgetBody spec={{ ...spec, no_data: undefined }} filter={{ range: '7d' }} q={ok([])} />),
}))`)
  assert.ok(h.empty.includes('data-state="empty"') && h.empty.includes('data-capture-id="overview.overhead-trend"') && h.empty.includes('No data'))
  assert.ok(!h.empty.includes('widget-retry') && !h.empty.includes('Could not load') && !h.empty.includes('>0<'))
  assert.ok(h.nullStat.includes('data-capture-id="overview.overhead-trend"'))
  assert.ok(h.noId.includes('data-state="empty"') && h.noId.includes('data-capture-id=""'), 'no register id: still empty, never an error')
})

test('testid_comes_from_spec', async () => {
  const h = await render(`
const f = { range: '7d' }
const mk = (kind, testid) => ({ id: 'w_' + kind, kind, metric: 'runs', testid, panel: 'p' })
console.log('@@' + JSON.stringify({
  loading: R(<WidgetBody spec={mk('stat', 'ct-tile-runs')} filter={f} q={{ loading: true, data: null, error: '' }} />),
  error: R(<WidgetBody spec={mk('bar', 'cost-error')} filter={f} q={{ loading: false, data: null, error: 'x' }} />),
  grid: R(<DashboardGrid dashboard={{ id: 'curated:control_tower', spec: { widgets: [
    { id: 'b', kind: 'stat', metric: 'runs', testid: 'ct-tile-denied', pos: { x: 3, y: 0 }, size: { w: 3, h: 2 } },
    { id: 'a', kind: 'stat', metric: 'runs', testid: 'ct-tile-runs', pos: { x: 0, y: 0 }, size: { w: 3, h: 2 } }] } }} filter={f} />),
}))`)
  assert.ok(h.loading.includes('data-testid="ct-tile-runs"') && h.loading.includes('data-state="loading"'))
  assert.ok(h.error.includes('data-testid="cost-error"') && h.error.includes('data-testid="cost-error-error"'))
  assert.ok(h.grid.includes('data-testid="dash-grid"') && h.grid.indexOf('ct-tile-runs') < h.grid.indexOf('ct-tile-denied'), 'reading order x within y')
  assert.ok(h.grid.includes('1 / span 3') && h.grid.includes('4 / span 3'))
})

test('filter_bar_options_come_from_schema_and_scope_and_view_switch_has_both_views', async () => {
  const h = await render(`
console.log('@@' + JSON.stringify({
  bar: R(<FilterBar filter={{ range: '30d', workspace: ['ws_a'] }} onChange={() => {}} windows={[{ id: '24h', label: '24h' }, { id: '30d', label: '30 days' }]} scopeOptions={{ workspace: [{ value: 'ws_a', label: 'Alpha' }, { value: 'ws_b', label: 'Beta' }], agent: [] }} />),
  plain: R(<FilterBar filter={{ range: '7d' }} onChange={() => {}} />),
  strings: R(<FilterBar filter={{ range: '7d' }} onChange={() => {}} windows={['24h', '7d']} />),
  sw: R(<ViewSwitch page="overview" view="classic" onChange={() => {}} />),
}))`)
  assert.ok(h.bar.includes('dash-range-24h') && h.bar.includes('dash-range-30d') && !h.bar.includes('dash-range-7d'))
  assert.ok(h.bar.includes('<select') && h.bar.includes('Alpha') && h.bar.includes('Beta') && !h.bar.includes('dash-scope-agent'))
  assert.ok(h.plain.includes('dash-range-24h') && h.plain.includes('dash-range-7d') && h.plain.includes('dash-range-30d') && !h.plain.includes('<select'))
  assert.ok(h.bar.includes('>30 days<') && h.bar.includes('>24h<'), 'the label is shown, not the id')
  assert.ok(h.strings.includes('dash-range-24h') && h.strings.includes('>7 days<') && !h.strings.includes('dash-range-30d'), 'plain id strings are tolerated')
  assert.ok(h.sw.includes('>Widgets<') && h.sw.includes('>Standard<') && /data-testid="view-switch-classic"[^>]*data-active="yes"|data-active="yes"[^>]*data-testid="view-switch-classic"/.test(h.sw))
})

// The wired pages (Overview, Control tower, Cost) render the editable dashboard: its toolbar (Add widget, Edit, Export, Import, Duplicate),
// the dashboard picker and, on Overview and Cost, the filter bar with the schema's labels. The Dashboard | Classic switch is the page's own.
test('each_wired_page_shows_the_editing_toolbar_picker_and_labelled_windows', async () => {
  const h = await render(`
import { OverviewDashboard } from ${P('components', 'ds', 'widgets', 'OverviewSwitch.jsx')}
import CostDashboard from ${P('components', 'ds', 'widgets', 'CostDashboard.jsx')}
import { ControlTowerTiles } from ${P('components', 'ds', 'widgets', 'ControlTowerPage.jsx')}
import EditableDashboardView from ${P('components', 'ds', 'widgets', 'Editor.jsx')}
const stat = (id, x) => ({ id, kind: 'stat', metric: 'runs', dimension: 'none', chart_type: 'number', title: id, pos: { x, y: 0 }, size: { w: 3, h: 2 } })
const schema = { metrics: [], dimensions: [], windows: [{ id: '24h', label: 'Last 24 hours' }, { id: '7d', label: 'Last 7 days' }, { id: '30d', label: 'Last 30 days' }, { id: '90d', label: 'Last 90 days' }, { id: 'period', label: 'This month' }] }
const dash = (page, extra = {}) => ({ id: 'curated:' + page, page, name: page, version: 1, read_only: true, curated_key: page, spec: { widgets: [stat('a', 0), stat('b', 3)], default_window: '7d', footer: ['as_of'] }, ...extra })
const init = (page, extra) => ({ dashboard: dash(page, extra), schema, list: { page, default: 'curated:' + page, dashboards: [{ id: 'curated:' + page, name: page, read_only: true }, { id: 'w1', name: 'Mine', read_only: false }] } })
console.log('@@' + JSON.stringify({
  overview: R(<OverviewDashboard initial={init('overview')} />),
  cost: R(<CostDashboard account initial={init('cost')} />),
  ct: R(<ControlTowerTiles win="7d" initial={init('control_tower')} />),
  mine: R(<EditableDashboardView page="overview" isAdmin initial={init('overview', { id: 'w1', read_only: false, curated_changed: true })} />),
  nonAdmin: R(<EditableDashboardView page="overview" isAdmin={false} initial={init('overview')} />),
  admin: R(<EditableDashboardView page="overview" isAdmin initial={init('overview')} />),
  copyOk: R(<EditableDashboardView page="overview" isAdmin initial={init('overview', { id: 'w1', read_only: false })} />),
}))`)
  // the wired pages are rendered here without an admin session: no edit controls, one small note, never an error
  for (const k of ['overview', 'cost', 'ct']) {
    for (const id of ['dash-export', 'dash-picker', 'dash-viewer-note']) assert.ok(h[k].includes(`data-testid="${id}"`), `${k} shows ${id}`)
    for (const id of ['dash-add', 'dash-edit', 'dash-import', 'dash-duplicate-btn', 'dash-default', 'dash-reset-original']) assert.ok(!h[k].includes(`data-testid="${id}"`), `${k} hides ${id} from a non-admin`)
    assert.ok(h[k].includes('Only workspace admins can edit dashboards') && !/read-only\. Duplicate/.test(h[k]), `${k}: the note, not the dead-end toast`)
    assert.ok(h[k].includes('curated, read-only') && h[k].includes('Mine'), `${k}: the picker lists the curated and the workspace dashboards`)
  }
  assert.ok(h.overview.includes('Last 24 hours') && h.overview.includes('data-testid="dash-range-24h"'), 'labels shown, ids sent')
  assert.ok(h.overview.includes('dash-range-7d') && !h.overview.includes('dash-range-90d'), 'the page offers its own ranges (24h, 7d, 30d)')
  assert.ok(h.cost.includes('dash-range-90d') && h.cost.includes('This month'), 'the account Cost page offers its own ranges, with their labels')
  assert.ok(!h.ct.includes('dash-filter-bar') && !h.ct.includes('dash-footer'), 'Control tower: the widgets and their toolbar only')
  assert.ok(h.mine.includes('dash-original-changed') && h.mine.includes('Reset to the new original') && h.mine.includes('Keep my version') && h.mine.includes('data-testid="dash-delete"') && h.mine.includes('data-testid="dash-default"'))
  // an admin on a curated dashboard: an always-visible primary Edit and Add widget (both make or reuse the workspace copy), no Reset yet
  assert.ok(/data-testid="dash-edit"/.test(h.admin) && h.admin.includes('data-testid="dash-add"') && h.admin.includes('data-testid="dash-import"') && !h.admin.includes('dash-viewer-note'))
  assert.ok(!h.admin.includes('dash-reset-original') && !h.admin.includes('data-testid="dash-delete"'), 'the curated original has no Reset and cannot be deleted')
  // the copy: Reset to original is offered, and Delete
  assert.ok(h.copyOk.includes('data-testid="dash-reset-original"') && h.copyOk.includes('Reset to original') && h.copyOk.includes('data-testid="dash-delete"'))
  assert.ok(h.nonAdmin.includes('data-testid="dash-viewer-note"') && !h.nonAdmin.includes('data-testid="dash-edit"') && !h.nonAdmin.includes('data-testid="dash-add"'))
})

test('the_pages_use_the_editable_dashboard_and_keep_the_classic_switch', async () => {
  const { readFileSync } = await import('node:fs')
  const src = (f) => readFileSync(join(DASH, 'src', 'components', 'ds', 'widgets', f), 'utf8')
  for (const f of ['OverviewSwitch.jsx', 'CostDashboard.jsx', 'ControlTowerPage.jsx']) {
    assert.ok(/from '\.\/Editor'/.test(src(f)) && !/from '\.\/DashboardView'/.test(src(f)), `${f} renders EditableDashboardView`)
  }
  for (const f of ['OverviewSwitch.jsx', 'AccountCostOverview.jsx', 'ControlTowerPage.jsx']) assert.ok(/<ViewSwitch /.test(src(f)) && /Classic|<Overview \/>|ControlTowerView/.test(src(f)), `${f} keeps the Dashboard | Classic switch`)
  assert.ok(/<ViewSwitch /.test(readFileSync(join(DASH, 'src', 'pages', 'hubs', 'CostHub.jsx'), 'utf8')), 'the local Cost hub keeps the switch')
})
