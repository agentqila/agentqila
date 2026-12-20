import test from 'node:test'
import assert from 'node:assert/strict'
import {
  DASH, tableRows, sortRows, nextSort, ariaSort, filterRows, providersOf, summaryTiles, toggleCompare, compareModels, comparePrompt,
  colorMap, colorOf, spendStack, latencyLines, shareSlices, detailSeries, contextGauge, emptyState, chartSummary, summaryUrl, seriesUrl,
  detailable, fmtUsd, fmtMs, fmtPct, fmtTokens, histogramLabel, failureCell, MIN_SAMPLES, OTHER, OTHER_VAR, SLOTS, COLUMNS,
} from './modelAnalytics.js'

const row = (o) => ({
  model: 'claude-opus-5-5', provider: 'Anthropic', family: 'opus', calls: 100, call_share: 0.5, cost: 12.5, cost_approximate: false,
  unpriced_requests: 0, price_state: 'priced', price_in_table: true, spend_share: 0.7, input_tokens: 1000, output_tokens: 20000,
  cache_read_tokens: 500000, cache_write_tokens: 40000, cache_hit_rate: 0.9, cache_savings: 30, avg_cost_per_call: 0.125,
  p50_ms: 2000, p95_ms: 9000, avg_ms: 3000, timed_requests: 100, tokens_per_s: 55, tokens_per_s_basis: 'measured', tokens_per_s_samples: 40,
  ttft_p50_ms: 800, ttft_p95_ms: 2000, ttft_samples: 90, thinking_share: 0.25, tool_share: 0.1, failure_rate: 0.02, failed_calls: 2,
  completion_known: 100, clients: 2, client_names: ['claude-code', 'codex'], runs: 12, context_window: 1000000, ...o,
})
const SUMMARY = {
  range: '7d', bucket_s: 10800, models: [
    row({}),
    row({ model: 'gpt-4o', provider: 'OpenAI', family: 'gpt', calls: 60, call_share: 0.3, cost: 4, spend_share: 0.2, cache_hit_rate: 0.2, p95_ms: 4000, failure_rate: 0.1, tokens_per_s_basis: 'estimated', ttft_p50_ms: null }),
    row({ model: 'mystery-1', provider: '', family: '', calls: 40, call_share: 0.2, cost: 0, price_state: 'unpriced', unpriced_requests: 40, price_in_table: false, spend_share: 0, p95_ms: null, failure_rate: null, tokens_per_s: null, tokens_per_s_basis: null, cost_approximate: false }),
  ],
  totals: { cost: 16.5, cost_approximate: false, unpriced_requests: 40, cache_hit_rate: 0.7, cache_savings: 35 },
  series: { top: ['claude-opus-5-5', 'gpt-4o'], other: OTHER, points: [
    { t: 0, spend: { 'claude-opus-5-5': 1, 'gpt-4o': 0.5 }, calls: {}, p95_ms: { 'claude-opus-5-5': 3000 } },
    { t: 10800000, spend: {}, calls: {}, p95_ms: {} },
    { t: 21600000, spend: { 'claude-opus-5-5': 2, [OTHER]: 0.25 }, calls: {}, p95_ms: { 'gpt-4o': 1500 } },
  ] },
}

test('table rows: spend cell flags unpriced and estimated, unknown figures are dashes', () => {
  const r = tableRows(SUMMARY)
  assert.equal(r.length, 3)
  assert.equal(r[0].spend.text, '$12.50'); assert.equal(r[0].spend.flag, null)
  assert.equal(r[2].spend.text, 'unpriced'); assert.equal(r[2].spend.flag, 'unpriced'); assert.equal(r[2].unpriced, true)
  assert.equal(r[2].p95, DASH); assert.equal(r[2].failure.text, DASH); assert.equal(r[2].speed.text, DASH)
  assert.equal(r[1].speed.basis, 'estimated'); assert.equal(r[0].speed.basis, 'measured')
  assert.equal(r[1].ttft.text, DASH)
  const est = tableRows({ models: [row({ cost_approximate: true })] })[0]
  assert.equal(est.spend.text, '≈$12.50'); assert.equal(est.spend.flag, 'est'); assert.match(est.spend.note, /est\./)
  const part = tableRows({ models: [row({ price_state: 'partly_unpriced', unpriced_requests: 5 })] })[0]
  assert.equal(part.spend.flag, 'partly'); assert.match(part.spend.note, /5 of 100 calls unpriced/)
  assert.deepEqual(tableRows(null), [])
  assert.equal(r[0].failure.text, '2.0%')
})

test('sort puts unknown values last in both directions and breaks ties by name', () => {
  const rows = tableRows(SUMMARY)
  assert.deepEqual(sortRows(rows, 'p95', 'desc').map((r) => r.model), ['claude-opus-5-5', 'gpt-4o', 'mystery-1'])
  assert.deepEqual(sortRows(rows, 'p95', 'asc').map((r) => r.model), ['gpt-4o', 'claude-opus-5-5', 'mystery-1'])
  assert.deepEqual(sortRows(rows, 'spend', 'desc').map((r) => r.model), ['claude-opus-5-5', 'gpt-4o', 'mystery-1'])
  assert.deepEqual(sortRows(rows, 'model', 'asc').map((r) => r.model), ['claude-opus-5-5', 'gpt-4o', 'mystery-1'])
  assert.deepEqual(sortRows(rows, 'provider', 'asc').map((r) => r.model), ['claude-opus-5-5', 'gpt-4o', 'mystery-1'])
  const same = tableRows({ models: [row({ model: 'b' }), row({ model: 'a' })] })
  assert.deepEqual(sortRows(same, 'calls', 'desc').map((r) => r.model), ['a', 'b'])
  assert.deepEqual(nextSort({ key: 'calls', dir: 'desc' }, 'calls'), { key: 'calls', dir: 'asc' })
  assert.deepEqual(nextSort({ key: 'calls', dir: 'desc' }, 'model'), { key: 'model', dir: 'asc' })
  assert.equal(ariaSort({ key: 'calls', dir: 'asc' }, 'calls'), 'ascending'); assert.equal(ariaSort({ key: 'calls', dir: 'asc' }, 'p95'), 'none')
  assert.ok(COLUMNS.every((c) => c.id && c.label))
})

test('filter by words and provider', () => {
  const rows = tableRows(SUMMARY)
  assert.deepEqual(filterRows(rows, { query: 'opus' }).map((r) => r.model), ['claude-opus-5-5'])
  assert.deepEqual(filterRows(rows, { query: 'openai gpt' }).map((r) => r.model), ['gpt-4o'])
  assert.deepEqual(filterRows(rows, { provider: 'Anthropic' }).length, 1)
  assert.deepEqual(filterRows(rows, { query: 'zzz' }), [])
  assert.equal(filterRows(rows, {}).length, 3)
  assert.deepEqual(providersOf(SUMMARY.models), ['Anthropic', 'OpenAI'])
})

test('tiles: five slots, unpriced count and the costliest model', () => {
  const t = summaryTiles(SUMMARY)
  assert.equal(t.length, 5)
  assert.equal(t[0].value, '3'); assert.equal(t[1].sub, '40 calls unpriced'); assert.equal(t[2].value, 'claude-opus-5-5'); assert.equal(t[4].value, '9.0s')
  const none = summaryTiles({ models: [], totals: {} })
  assert.equal(none[2].value, DASH); assert.equal(none[4].value, DASH); assert.equal(none[1].value, DASH)
})

test('compare: 2 to 4 models, best marked only when values differ, unpriced has no cost per 1k', () => {
  assert.deepEqual(toggleCompare([], 'a'), ['a']); assert.deepEqual(toggleCompare(['a'], 'a'), [])
  assert.deepEqual(toggleCompare(['a', 'b', 'c', 'd'], 'e'), ['a', 'b', 'c', 'd'])
  assert.match(comparePrompt(0), /2 to 4/); assert.match(comparePrompt(1), /1 more model to compare/); assert.equal(comparePrompt(2), '')
  const m = compareModels(SUMMARY.models, ['claude-opus-5-5', 'gpt-4o', 'mystery-1'])
  const by = Object.fromEntries(m.map((x) => [x.id, x]))
  assert.equal(by.cost1k.values[0].text, '$0.6250'); assert.equal(by.cost1k.values[2].text, DASH)
  assert.equal(by.p95.values.find((v) => v.model === 'gpt-4o').best, true)
  assert.equal(by.hit.values.find((v) => v.model === 'claude-opus-5-5').best, true)
  assert.equal(by.fail.values.find((v) => v.model === 'claude-opus-5-5').best, true)
  assert.equal(by.fail.values[2].text, DASH)
  const tie = compareModels([row({ model: 'a' }), row({ model: 'b' })], ['a', 'b'])
  assert.ok(tie.every((x) => x.values.every((v) => !v.best)))
  assert.equal(compareModels(SUMMARY.models, ['nope']).every((x) => x.values.length === 0), true)
})

test('colours: top eight keep one colour per model, the rest and Other are grey', () => {
  const rows = Array.from({ length: 10 }, (_, i) => row({ model: `m${String.fromCharCode(97 + i)}`, calls: 100 - i }))
  const map = colorMap(rows)
  assert.equal(Object.keys(map).length, SLOTS.length)
  assert.equal(new Set(Object.values(map)).size, SLOTS.length)
  assert.equal(colorOf(map, 'mj'), OTHER_VAR); assert.equal(colorOf(map, OTHER), OTHER_VAR)
  assert.equal(colorOf(map, 'ma'), map.ma)
  assert.equal(colorMap(rows.slice().reverse()).ma, map.ma) // order of arrival changes nothing
})

test('spend stack: gaps are null, never zero; Other appears only when present', () => {
  const s = spendStack(SUMMARY)
  assert.deepEqual(s.keys, ['claude-opus-5-5', 'gpt-4o', OTHER])
  assert.equal(s.points[1].total, null); assert.equal(s.points[1].values['gpt-4o'], null)
  assert.equal(s.points[0].total, 1.5); assert.equal(s.points[2].values[OTHER], 0.25); assert.equal(s.hasData, true)
  const noOther = spendStack({ ...SUMMARY, series: { ...SUMMARY.series, points: [SUMMARY.series.points[0]] } })
  assert.deepEqual(noOther.keys, ['claude-opus-5-5', 'gpt-4o'])
  assert.equal(spendStack(null).hasData, false)
  const l = latencyLines(SUMMARY)
  assert.equal(l.points[0].values['gpt-4o'], null); assert.equal(l.points[2].values['gpt-4o'], 1500); assert.equal(l.hasData, true)
  assert.equal(latencyLines({ series: { top: ['a'], points: [{ t: 0, p95_ms: {} }] } }).hasData, false)
})

test('share slices: by spend leaves unpriced models out and says so; the uncoloured fold into Other', () => {
  const colors = { 'claude-opus-5-5': 'c1', 'gpt-4o': 'c2' }
  const s = shareSlices(SUMMARY.models, 'spend', colors)
  assert.deepEqual(s.slices.map((x) => x.model), ['claude-opus-5-5', 'gpt-4o'])
  assert.deepEqual(s.unpricedModels, ['mystery-1']); assert.ok(Math.abs(s.slices.reduce((a, x) => a + x.share, 0) - 1) < 1e-9)
  const c = shareSlices(SUMMARY.models, 'calls', { 'claude-opus-5-5': 'c1' })
  assert.deepEqual(c.slices.map((x) => x.model), ['claude-opus-5-5', OTHER]); assert.equal(c.unpricedModels.length, 0)
  assert.equal(shareSlices([], 'spend', {}).slices.length, 0)
  assert.equal(shareSlices([row({ price_state: 'unpriced', cost: 0 })], 'spend', {}).total, 0)
})

test('detail series: per measure data flags', () => {
  const d = detailSeries({ bucket_s: 3600, points: [{ t: 0, calls: 0, cost: null, cache_hit: null, p50_ms: null, p95_ms: null }, { t: 3600000, calls: 4, cost: 1, cache_hit: 0.5, p50_ms: 100, p95_ms: 300 }] })
  assert.deepEqual([d.spend.hasData, d.calls.hasData, d.latency.hasData, d.cache.hasData], [true, true, true, true])
  const e = detailSeries({ points: [{ t: 0, calls: 0, cost: null, cache_hit: null, p50_ms: null, p95_ms: null }] })
  assert.deepEqual([e.spend.hasData, e.calls.hasData, e.latency.hasData, e.cache.hasData], [false, false, false, false])
  assert.equal(detailSeries(null).points.length, 0)
  assert.equal(histogramLabel({ from_ms: 0, to_ms: 500 }), 'under 500ms'); assert.equal(histogramLabel({ from_ms: 64000, to_ms: null }), 'over 64s')
  assert.equal(histogramLabel({ from_ms: 1000, to_ms: 2000 }), '1s to 2s')
})

test('context gauge: only with a known window', () => {
  assert.equal(contextGauge(null).state, 'none')
  assert.equal(contextGauge({ window: null, p95_tokens: 5000, max_tokens: 9000 }).state, 'no_window')
  assert.match(contextGauge({ window: null, p95_tokens: 5000, max_tokens: 9000 }).text, /not known/)
  const g = contextGauge({ window: 200000, avg_tokens: 1000, p95_tokens: 50000, max_tokens: 100000, p95_pct: 0.25, max_pct: 0.5 })
  assert.equal(g.state, 'ok'); assert.match(g.text, /25\.0%/)
  assert.equal(contextGauge({ window: 200000, p95_tokens: null }).state, 'none')
  const few = contextGauge({ window: 200000, p95_tokens: null, p95_note: 'n < 20', max_tokens: 90000, max_pct: 0.45 })
  assert.equal(few.state, 'few'); assert.match(few.text, /p95 request: — \(n < 20\)/)
})

test('empty states carry a reason; summaries name the largest series', () => {
  assert.match(emptyState('calls', { range: '7d' }).reason, /last 7 days/)
  assert.match(emptyState('calls', { range: '24h', filtered: true }).reason, /selected clients/)
  assert.equal(emptyState('timing').title, 'No data in this window')
  assert.match(emptyState('tools').reason, /tool decisions/)
  assert.match(emptyState('cost').reason, /price/)
  assert.match(chartSummary('spend', spendStack(SUMMARY), { range: '7d' }), /claude-opus-5-5 at \$3\.00/)
  assert.match(chartSummary('spend', spendStack(null), { range: '7d' }), /no data/)
  assert.match(chartSummary('share', shareSlices(SUMMARY.models, 'spend', { 'claude-opus-5-5': 1, 'gpt-4o': 2 }), { range: '7d', by: 'spend' }), /claude-opus-5-5 76%/)
  assert.match(chartSummary('latency', latencyLines(SUMMARY), { range: '7d' }), /claude-opus-5-5 at 3\.0s/)
  assert.match(chartSummary('hist', [{ from_ms: 0, to_ms: 500, calls: 3 }, { from_ms: 500, to_ms: 1000, calls: 9 }], { range: '24h' }), /500ms to 1s with 9 calls/)
  assert.match(chartSummary('series', [{ t: 0, cost: 1 }, { t: 1, cost: 3 }], { range: '24h', field: 'cost', label: 'Spend', fmt: (v) => fmtUsd(v, 2) }), /from \$1\.00 to \$3\.00, latest \$3\.00/)
  assert.match(chartSummary('bars', [{ label: 'codex', value: 4 }], { label: 'By client', fmt: String }), /codex 4/)
  assert.match(chartSummary('bars', [], { label: 'By client', fmt: String }), /no data/)
})

test('a withheld p95 is a dash with the reason; the failure rate says HTTP errors are excluded', () => {
  const r = tableRows({ models: [row({ p95_ms: null, p95_note: 'n < 20', timed_requests: 7 })] })[0]
  assert.equal(r.p95, DASH); assert.match(r.p95Title, /n < 20.*20 or more timed calls.*has 7/)
  assert.equal(tableRows({ models: [row({})] })[0].p95Title, '')
  assert.match(failureCell(row({})).title, /HTTP errors excluded/)
  assert.match(COLUMNS.find((c) => c.id === 'failure').hint, /HTTP errors excluded/)
  const t = summaryTiles({ models: [row({ p95_ms: null, p95_note: 'n < 20' })], totals: {} })
  assert.equal(t[4].value, DASH); assert.match(t[4].sub, /n < 20 calls for every model/)
  assert.equal(MIN_SAMPLES, 20)
})

test('urls and formatting', () => {
  assert.equal(summaryUrl('7d', ''), '/api/models/summary?range=7d')
  assert.equal(summaryUrl('bogus', 'a,b'), '/api/models/summary?range=24h&clients=a%2Cb')
  assert.equal(seriesUrl('anthropic/claude-x:1@2+3', '30d', 'codex'), '/api/models/anthropic/claude-x%3A1%402%2B3/series?range=30d&clients=codex')
  assert.equal(detailable('claude-opus-5-5'), true); assert.equal(detailable('bad model'), false); assert.equal(detailable(''), false)
  assert.equal(detailable('x'.repeat(129)), false)
  assert.equal(fmtUsd(0.00423), '$0.0042'); assert.equal(fmtUsd(null), DASH); assert.equal(fmtUsd(1234.5, 2), '$1,234.50')
  assert.equal(fmtMs(850), '850ms'); assert.equal(fmtMs(1500), '1.5s'); assert.equal(fmtMs(NaN), DASH)
  assert.equal(fmtPct(0.002), '0.2%'); assert.equal(fmtPct(undefined), DASH)
  assert.equal(fmtTokens(1500000), '1.5M'); assert.equal(fmtTokens(2500), '2.5K'); assert.equal(fmtTokens(7), '7')
})
