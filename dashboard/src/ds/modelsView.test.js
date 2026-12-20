// Render tests of Cost > By model (react-dom/server over an esbuild bundle, like hubMount.test.js): every state of the body
// (loading, failed, empty, partial, full), the detail panel, the comparison strip and the charts' accessibility contract.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH_DIR = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH_DIR, 'package.json'))
const P = (...a) => join(DASH_DIR, 'src', ...a).split(String.fromCharCode(92)).join('/')

const entry = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { ModelsBody } from ${JSON.stringify(P('components', 'models', 'ModelsView.jsx'))}
import ModelDetail from ${JSON.stringify(P('components', 'models', 'ModelDetail.jsx'))}
import { ChartCard, StackedColumns, Lines, Donut } from ${JSON.stringify(P('components', 'models', 'ModelCharts.jsx'))}
import { tableRows } from ${JSON.stringify(P('ds', 'modelAnalytics.js'))}
const row = (o) => ({ model: 'claude-opus-5-5', provider: 'Anthropic', family: 'opus', calls: 100, call_share: 0.5, cost: 12.5, cost_approximate: false, unpriced_requests: 0, price_state: 'priced', price_in_table: true, spend_share: 0.7, input_tokens: 1000, output_tokens: 20000, cache_read_tokens: 500000, cache_write_tokens: 40000, cache_hit_rate: 0.9, cache_savings: 30, p50_ms: 2000, p95_ms: 9000, avg_ms: 3000, timed_requests: 100, tokens_per_s: 55, tokens_per_s_basis: 'measured', tokens_per_s_samples: 40, ttft_p50_ms: 800, ttft_p95_ms: 2000, ttft_samples: 90, thinking_share: 0.25, tool_share: 0.1, failure_rate: 0.02, failed_calls: 2, completion_known: 100, clients: 2, client_names: ['claude-code', 'codex'], runs: 12, context_window: 1000000, ...o })
const T = [0, 10800000, 21600000]
const summary = { range: '7d', hours: 168, bucket_s: 10800, available: true, models: [row({}), row({ model: 'gpt-4o', provider: 'OpenAI', family: 'gpt', calls: 60, call_share: 0.3, cost: 4, cost_approximate: true, spend_share: 0.2, p95_ms: 4000, tokens_per_s_basis: 'estimated', ttft_p50_ms: null }), row({ model: 'mystery-1', provider: '', family: '', calls: 40, call_share: 0.2, cost: 0, price_state: 'unpriced', unpriced_requests: 40, price_in_table: false, spend_share: 0, p95_ms: null, failure_rate: null, tokens_per_s: null, tokens_per_s_basis: null })],
  totals: { cost: 16.5, cost_approximate: true, unpriced_requests: 40, cache_hit_rate: 0.7, cache_savings: 35 },
  series: { top: ['claude-opus-5-5', 'gpt-4o'], other: '__other', points: [{ t: T[0], spend: { 'claude-opus-5-5': 1, 'gpt-4o': 0.5 }, calls: {}, p95_ms: { 'claude-opus-5-5': 3000 } }, { t: T[1], spend: {}, calls: {}, p95_ms: {} }, { t: T[2], spend: { 'claude-opus-5-5': 2 }, calls: {}, p95_ms: { 'gpt-4o': 1500 } }] } }
const detail = { model: 'claude-opus-5-5', range: '7d', bucket_s: 10800, available: true, calls: 100, cost: 12.5, cost_per_call: 0.125, unpriced_requests: 0,
  points: [{ t: T[0], calls: 4, cost: 1, cache_hit: 0.8, p50_ms: 1000, p95_ms: 3000 }, { t: T[1], calls: 0, cost: null, cache_hit: null, p50_ms: null, p95_ms: null }, { t: T[2], calls: 6, cost: 2, cache_hit: 0.9, p50_ms: 1200, p95_ms: 5000 }],
  latency_histogram: [{ from_ms: 0, to_ms: 500, calls: 1 }, { from_ms: 500, to_ms: 1000, calls: 5 }, { from_ms: 1000, to_ms: null, calls: 2 }],
  by_client: [{ key: 'claude-code', label: 'Claude Code', calls: 80, cost: 10, cost_approximate: false, unpriced_requests: 0, cache_hit: 0.9 }],
  by_agent_type: [{ key: '', label: 'main agent', calls: 70, cost: 9, cost_approximate: false, unpriced_requests: 0, cache_hit: 0.9 }, { key: 'explore', label: 'explore', calls: 30, cost: 3.5, cost_approximate: false, unpriced_requests: 0, cache_hit: 0.8 }],
  context: { window: 1000000, avg_tokens: 20000, p95_tokens: 90000, max_tokens: 150000, p95_pct: 0.09, max_pct: 0.15 },
  tools: { available: true, rows: [{ tool: 'Bash', calls: 40 }, { tool: 'Read', calls: 25 }] } }
const ui = (o) => ({ sort: { key: 'spend', dir: 'desc' }, query: '', provider: '', compare: [], open: '', shareBy: 'spend', ...o })
const noop = () => {}
const on = { sort: noop, query: noop, provider: noop, compare: noop, clearCompare: noop, open: noop, shareBy: noop, reload: noop, reloadDetail: noop }
const body = (state, u, o = {}) => renderToString(<MemoryRouter><ModelsBody state={state} range={o.range || '7d'} filtered={!!o.filtered} ui={ui(u)} on={on} detail={o.detail || { loading: true, data: null, error: '' }} detailRow={o.row || null} /></MemoryRouter>)
const rows = tableRows(summary)
const out = {}
out.loading = body({ loading: true, data: null, error: '' })
out.error = body({ loading: false, data: null, error: 'request failed (HTTP 503)' })
out.none = body({ loading: false, data: null, error: '' })
out.full = body({ loading: false, data: summary, error: '' })
out.empty = body({ loading: false, data: { ...summary, models: [], totals: {}, series: { top: [], points: [] } }, error: '' })
out.emptyFiltered = body({ loading: false, data: { ...summary, models: [], totals: {}, series: { top: [], points: [] } }, error: '' }, {}, { filtered: true, range: '24h' })
out.unavailable = body({ loading: false, data: { available: false, reason: 'this read took longer than the dashboard allows (10 s)', models: [], totals: {}, series: { top: [], points: [] } }, error: '' })
out.fewSamples = body({ loading: false, data: { ...summary, models: [row({ p95_ms: null, p95_note: 'n < 20', timed_requests: 7 })] }, error: '' })
out.sortedAsc = body({ loading: false, data: summary, error: '' }, { sort: { key: 'calls', dir: 'asc' } })
out.filtered = body({ loading: false, data: summary, error: '' }, { query: 'gpt' })
out.noMatch = body({ loading: false, data: summary, error: '' }, { query: 'zzz' })
out.compare2 = body({ loading: false, data: summary, error: '' }, { compare: ['claude-opus-5-5', 'gpt-4o'] })
out.compare1 = body({ loading: false, data: summary, error: '' }, { compare: ['gpt-4o'] })
out.noTiming = body({ loading: false, data: { ...summary, series: { ...summary.series, points: summary.series.points.map((p) => ({ ...p, p95_ms: {} })) } }, error: '' })
out.calls = body({ loading: false, data: summary, error: '' }, { shareBy: 'calls' })
out.open = body({ loading: false, data: summary, error: '' }, { open: 'claude-opus-5-5' }, { detail: { loading: false, data: detail, error: '' }, row: rows[0] })
const dd = (state, m = 'claude-opus-5-5', r = rows[0]) => renderToString(<MemoryRouter><ModelDetail model={m} row={r} state={state} range="7d" colors={{ 'claude-opus-5-5': 'var(--mv-s1)' }} onReload={noop} onClose={noop} /></MemoryRouter>)
out.dLoading = dd({ loading: true, data: null, error: '' })
out.dError = dd({ loading: false, data: null, error: 'request failed (HTTP 500)' })
out.dNoTools = dd({ loading: false, data: { ...detail, tools: { available: false, reason: 'tool decisions are not recorded on this install' }, context: { window: null, avg_tokens: 1, p95_tokens: 5000, max_tokens: 9000, p95_pct: null, max_pct: null } }, error: '' })
out.dEmpty = dd({ loading: false, data: { ...detail, calls: 0, points: detail.points.map((p) => ({ ...p, calls: 0, cost: null, cache_hit: null, p50_ms: null, p95_ms: null })), latency_histogram: [], by_client: [], by_agent_type: [], context: null, tools: { available: true, rows: [] } }, error: '' })
out.dTimeout = dd({ loading: false, data: { ...detail, available: false, reason: 'this read took longer than the dashboard allows (10 s)' }, error: '' })
out.card = renderToString(<ChartCard title="T" question="Q?" summary="S" empty={null} table={{ columns: ['a', 'b'], rows: [['x', '1']] }}><i /></ChartCard>)
out.lone = renderToString(<Lines points={[{ label: 'a', values: { k: null } }, { label: 'b', values: { k: 5 } }, { label: 'c', values: { k: null } }]} keys={['k']} colors={{ k: 'red' }} />)
out.stack1 = renderToString(<StackedColumns points={[{ label: 'a', values: { k: 2 }, total: 2 }]} keys={['k']} colors={{ k: 'red' }} />)
out.donutOne = renderToString(<Donut slices={[{ model: 'k', value: 1, share: 1 }]} colors={{ k: 'red' }} centre="$1" sub="spend" />)
console.log('@@' + JSON.stringify(out))
`

let html
test('bundle and render', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-models-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), entry)
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH_DIR, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], maxBuffer: 1 << 26 })
    html = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
  assert.ok(html.full)
})

const has = (k, ...xs) => xs.forEach((x) => assert.ok(x instanceof RegExp ? x.test(html[k]) : html[k].includes(x), `${k} should contain ${x}`))
const hasNot = (k, ...xs) => xs.forEach((x) => assert.ok(x instanceof RegExp ? !x.test(html[k]) : !html[k].includes(x), `${k} should not contain ${x}`))
const count = (k, re) => (html[k].match(re) || []).length

test('loading, failed and missing reads say so and draw nothing else', () => {
  has('loading', 'models-loading', 'Reading model analytics'); hasNot('loading', 'models-tiles')
  has('error', 'models-error', 'could not be read', 'HTTP 503', 'Try again', 'role="alert"'); hasNot('error', 'models-tiles', 'No data in this window')
  has('none', 'models-none')
})

test('full state: five tiles, three charts, the table, collapsible sections', () => {
  assert.equal(count('full', /data-testid="models-tile-/g), 5)
  assert.equal(count('full', /data-slot="label"/g) >= 5, true)
  has('full', 'grid-cols-1 sm:grid-cols-2 md:grid-cols-3 xl:grid-cols-5', 'items-stretch')
  has('full', 'chart-spend', 'chart-share', 'chart-latency', 'models-table-section', 'models-compare')
  assert.equal(count('full', /data-testid="model-row"/g), 3)
  assert.ok(count('full', /aria-expanded="true"/g) >= 3)
  assert.ok(count('full', /aria-controls="[^"]+"/g) >= 3)
  has('full', 'tabular-nums')
})

test('every chart states its question, has an aria summary, a table toggle and a legend for 2+ series', () => {
  for (const q of ['Which model took the money, and when?', 'How is the spend split between models?', 'Which model is slowest at the tail, and did that change?']) has('full', q)
  has('full', /role="group" aria-label="Stacked columns of spend in dollars per time bucket over the last 7 days/, /role="group" aria-label="Share of spend by model over the last 7 days: claude-opus-5-5/, /aria-label="Lines of p95 latency in seconds per time bucket/)
  assert.ok(count('full', /data-testid="show-as-table"/g) >= 3)
  assert.ok(count('full', /aria-pressed="false"[^>]*aria-controls|aria-controls[^>]*aria-pressed="false"/g) >= 3)
  assert.ok(count('full', /data-testid="chart-legend"/g) >= 2)
  has('full', 'data-testid="share-unpriced"', 'Not in the spend share', /\(unpriced\): (<!-- -->)?mystery-1/)
  assert.equal(count('card', /Show as table/g), 1)
  has('card', 'T', 'Q?', 'aria-label="S"')
  // the table view is a real table with the same numbers
  has('calls', 'Share of calls by model', 'How are the calls split between models?')
})

test('the table: sort state, unpriced and estimated labels, measured vs estimated basis, dashes for unknown', () => {
  has('full', 'aria-sort="descending"', 'data-testid="sort-p95"', 'unpriced model', '≈$4.00', 'measured', 'est.', 'models-unpriced-note', 'mystery-1')
  assert.equal(count('full', /aria-sort="(ascending|descending)"/g), 1)
  has('sortedAsc', 'aria-sort="ascending"')
  has('full', /Compare claude-opus-5-5/, 'type="checkbox"')
  has('full', '>—<')
  has('full', 'Showing 3 of 3', 'Filter models', 'models-id-note', 'dated and provider-prefixed ids of the same model are separate rows')
  has('full', 'bg-[var(--mv-surface)]'); hasNot('full', 'bg-[#0b0f14]')
  has('fewSamples', 'n &lt; 20', 'a p95 needs 20 or more timed calls')
  assert.equal(count('filtered', /data-testid="model-row"/g), 1); has('filtered', 'Showing 1 of 3')
  has('noMatch', 'models-no-match', 'No model matches this filter.'); hasNot('noMatch', 'data-testid="model-row"')
})

test('empty states: No data in this window with the reason, the filter variant, and the timeout answer', () => {
  has('empty', 'models-empty', 'No data in this window', 'No model calls were recorded in the last 7 days')
  assert.ok(count('empty', /data-testid="chart-empty"/g) >= 3); hasNot('empty', 'data-testid="model-row"', 'show-as-table')
  has('emptyFiltered', 'The selected clients made no model calls in the last 24 hours')
  has('unavailable', 'models-unavailable', 'longer than the dashboard allows', 'role="alert"')
  has('noTiming', 'No call in the last 7 days recorded a latency')
})

test('comparison strip: prompt below two, tiles with a best word from two models', () => {
  has('full', 'models-compare', 'Select 2 to 4 models'); hasNot('full', 'data-testid="compare-strip"')
  has('compare1', 'Select 1 more model to compare')
  has('compare2', 'data-testid="compare-strip"', 'Spend per 1k output tokens', 'p95 latency', 'Cache hit rate', 'Failure rate', ' best', 'lower is better', 'higher is better', 'Clear the comparison')
})

test('detail panel: every chart, context gauge as a meter, tools, by client and agent type', () => {
  has('open', 'models-detail', 'Detail of claude-opus-5-5', 'model-detail', 'detail-spend', 'detail-calls', 'detail-latency', 'detail-cache', 'detail-histogram', 'detail-context', 'detail-clients', 'detail-agents', 'detail-tools')
  has('open', 'role="meter"', 'aria-valuenow="9"', 'Bash', 'main agent', 'explore', 'Claude Code', 'Close the detail')
  has('open', 'under 500ms', 'over 1s')
  has('open', 'Which tools did claude-opus-5-5 ask the client to run most?')
  assert.equal(count('open', /data-testid="detail-tiles"/g), 1)
})

test('detail panel states: loading, failed, a model with no window or no tools, empty, timed out', () => {
  has('dLoading', 'detail-loading', /Reading (<!-- -->)?claude-opus-5-5/)
  has('dError', 'detail-error', 'request failed (HTTP 500)', 'Try again')
  has('dNoTools', 'tool decisions are not recorded on this install', 'context window is not known'); hasNot('dNoTools', 'role="meter"')
  assert.ok(count('dEmpty', /data-testid="chart-empty"/g) >= 6); has('dEmpty', 'No data in this window', 'recorded a latency', 'No tool call was recorded')
  has('dTimeout', 'detail-unavailable', 'longer than the dashboard allows')
})

test('chart marks: a lone point is a marker, gaps are not zeros, a single series needs no legend', () => {
  has('lone', '<circle'); hasNot('lone', '<polyline')
  has('stack1', 'data-testid="chart-readout"', 'Hover or focus a column to read it.')
  has('donutOne', 'share-list', '100%')
})
