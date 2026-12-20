import test from 'node:test'
import assert from 'node:assert/strict'
import {
  loopsLoad, KINDS, SERIES, slotVar, guardSeriesUrl, bucketLabel, bucketTitle, seriesOf, chartRows, delta, chartState, emptyReason, summaryText, tableModel,
  ruleBars, clientBars, toolBars, barTable, barSummary, healthTiles, CHART_TEXT,
} from './guardCharts.js'

const T0 = '2026-11-08T12:00:00+00:00'
const buckets = () => [
  { t: '2026-11-08T11:00:00+00:00', n: { warn: 2, block: 1, stop: 0 }, prev: 1 },
  { t: T0, n: { warn: 0, block: 3, stop: 1 }, prev: 4 },
]
const firings = (extra = {}) => ({ kind: 'firings', range: '24h', unit: 'hour', available: true, categories: ['warn', 'block', 'stop'], buckets: buckets(),
  totals: { warn: 2, block: 4, stop: 1 }, total: 7, previous_total: 5, blocks: 5, runs: 3, ...extra })

test('every kind has series in stack order, each with one palette slot, no slot used twice in a chart', () => {
  for (const k of KINDS) {
    const slots = SERIES[k].map(s => s.slot).filter(s => s !== 'muted')
    assert.equal(new Set(slots).size, slots.length, k)
    assert.ok(slots.every(s => s >= 1 && s <= 8))
    assert.equal(new Set(SERIES[k].map(s => s.id)).size, SERIES[k].length)
  }
  assert.equal(slotVar(3), 'var(--gv-s3)')
  assert.equal(slotVar('muted'), 'var(--gv-muted)')
})

test('colour follows the category: the same category has the same slot whatever the data', () => {
  const a = seriesOf('firings', firings())
  const b = seriesOf('firings', firings({ totals: { warn: 0, block: 0, stop: 9 }, categories: ['warn', 'block', 'stop'] }))
  assert.deepEqual(a.map(s => s.color), b.map(s => s.color))
  assert.deepEqual(a.map(s => s.total), [2, 4, 1])
})

test('the loops chart reads the loop series off the firings answer; a failed or unavailable read shows through, never zeros', () => {
  const loops = { kind: 'loops', total: 3, buckets: [], totals: {} }
  assert.deepEqual(loopsLoad({ loading: false, error: '', data: { ...firings(), loops } }).data, loops)
  assert.equal(loopsLoad({ loading: false, error: 'HTTP 500', data: null }).error, 'HTTP 500')
  const down = { loading: false, error: '', data: { available: false, reason: 'slow' } }
  assert.equal(loopsLoad(down), down)
  assert.equal(chartState({ ...loopsLoad(down), chart: 'loops' }).kind, 'unavailable')
  assert.equal(loopsLoad({ loading: true, error: '', data: null }).loading, true)
  assert.equal(chartState({ ...loopsLoad({ loading: false, error: '', data: firings() }), chart: 'loops' }).kind, 'error') // an answer without loops is unreadable, not zero
})

test('the url validates kind and range and carries the clients as the filter wrote them', () => {
  assert.equal(guardSeriesUrl('tools', '24h'), '/api/guard/series?kind=tools&range=24h')
  assert.equal(guardSeriesUrl('nope', '1y'), '/api/guard/series?kind=firings&range=7d')
  assert.equal(guardSeriesUrl('firings', '30d', 'codex,(unknown)'), '/api/guard/series?kind=firings&range=30d&clients=codex,(unknown)')
})

test('bucket labels by unit, UTC', () => {
  assert.equal(bucketLabel(T0, 'hour'), '12:00')
  assert.equal(bucketLabel(T0, '6h'), '11-08 12:00')
  assert.equal(bucketLabel(T0, 'day'), '11-08')
  assert.equal(bucketLabel('garbage', 'day'), '')
  assert.equal(bucketTitle(T0, 'hour'), '2026-11-08 12:00 UTC')
  assert.equal(bucketTitle(T0, 'day'), '2026-11-08 UTC')
})

test('chart rows carry a count per series, the total and the same time one window before', () => {
  const r = chartRows('firings', firings())
  assert.deepEqual(r.map(x => [x.warn, x.block, x.stop, x.total, x.previous]), [[2, 1, 0, 3, 1], [0, 3, 1, 4, 4]])
  assert.equal(r[0].label, '11:00')
  assert.deepEqual(chartRows('firings', null), [])
})

test('delta: up, down, same, new and none, with the percent computed once', () => {
  assert.deepEqual(delta(6, 4, '7d'), { dir: 'up', pct: 50, text: 'up 50% on the 7 days before (4)' })
  assert.equal(delta(1, 4, '24h').dir, 'down')
  assert.equal(delta(1, 4, '24h').pct, 75)
  assert.equal(delta(3, 3, '30d').dir, 'same')
  assert.equal(delta(3, 0, '30d').dir, 'new')
  assert.equal(delta(0, 0, '7d').dir, 'none')
  assert.equal(delta(0, 4, '7d').text, 'down 100% on the 7 days before (4)')
})

test('a failed read is an error, never an empty chart; an empty window says why and that it is a real zero', () => {
  assert.equal(chartState({ loading: true, data: null }).kind, 'loading')
  const e = chartState({ loading: false, error: 'HTTP 500', data: null })
  assert.deepEqual([e.kind, e.reason], ['error', 'HTTP 500'])
  assert.equal(chartState({ loading: false, data: null }).kind, 'error')
  const u = chartState({ data: { available: false, timed_out: true, reason: 'took longer than 10 s' } })
  assert.deepEqual([u.kind, u.reason], ['unavailable', 'took longer than 10 s'])
  const z = chartState({ data: firings({ total: 0, totals: {} }), chart: 'firings', range: '7d', filtered: true })
  assert.equal(z.kind, 'empty')
  assert.match(z.reason, /No guard action fired in the last 7 days for the selected clients\. This is a real zero/)
  assert.equal(chartState({ data: firings(), chart: 'firings', range: '24h' }).kind, 'ready')
  for (const c of Object.keys(CHART_TEXT)) assert.ok(emptyReason(c, '24h', false).length > 20, c)
})

test('the text alternative names the question, the total, the change and the biggest series', () => {
  const t = summaryText('firings', firings(), '24h')
  assert.match(t, /How often did the guard act/)
  assert.match(t, /7 actions in the last 24 hours/)
  assert.match(t, /up 40% on the 24 hours before \(5\)/)
  assert.match(t, /Most: Block 4, Warn 2, Stop session 1/)
  assert.match(t, /Busiest hour: 2026-11-08 12:00 UTC with 4/)
  assert.match(summaryText('firings', firings({ total: 0 }), '24h'), /No guard action fired/)
})

test('the table has the same numbers as the chart', () => {
  const m = tableModel('firings', firings())
  assert.deepEqual(m.columns, ['Time (UTC)', 'Warn', 'Block', 'Stop session', 'Total', 'Same time, window before'])
  assert.deepEqual(m.rows[0], ['2026-11-08 11:00 UTC', 2, 1, 0, 3, 1])
  assert.equal(m.rows.reduce((a, r) => a + r[4], 0), 7)
})

test('rule, client and tool bars keep the server counts and shares; a missing share is empty, never 0%', () => {
  const rules = ruleBars({ top_rules: [{ rule_id: 'builtin.loop', name: 'Loop', count: 4, warn: 1, block: 3, previous: 0, share_pct: 57.1 }, { rule_id: 'x', count: 3, warn: 3, block: 0, previous: 3 }] }, '7d')
  assert.deepEqual([rules[0].label, rules[0].share, rules[0].change], ['Loop', '57.1%', 'new: none in the 7 days before'])
  assert.equal(rules[1].label, 'x')
  assert.equal(rules[1].share, '')
  assert.equal(barTable('rules', rules).rows[1][4], '—')
  const cl = clientBars({ by_client: [{ client: 'codex', count: 2, warn: 1, block: 1, runs: 1, share_pct: 100 }] })
  assert.deepEqual(barTable('clients', cl).rows[0], ['codex', 2, 1, 1, 1, '100%'])
  const tb = toolBars({ by_tool: [{ tool: 'Bash', count: 10, refused: 3, failed: 1, by: { approved: 5, rejected_user: 1, denied_rule: 2, denied_hook: 0, failed: 1 } }] })
  assert.deepEqual(tb[0].by, { approved: 5, rejected_user: 1, denied_rule: 2, denied_hook: 0, failed: 1 })
  assert.equal(tb[0].rest, 1)
  assert.equal(barTable('tools', tb).rows[0][0], 'Bash')
  assert.match(barSummary('rules', rules, '7d'), /Which rules acted most\? 2 shown in the last 7 days; most: Loop 4, x 3/)
  assert.match(barSummary('rules', [], '7d'), /No rule acted/)
  assert.deepEqual(ruleBars(null), [])
})

test('the health strip measures what it can and says why it cannot measure the rest', () => {
  const tiles = healthTiles(firings(), { available: true, total: 20, previous_total: 10, refused: 5 }, '7d')
  const by = Object.fromEntries(tiles.map(t => [t.key, t]))
  assert.equal(by['block-rate'].value, '71.4%')
  assert.match(by['block-rate'].sub, /5 of 7 guard actions were blocks or stops/)
  assert.equal(by.runs.value, '3')
  assert.equal(by['tool-refusal'].value, '25.0%')
  assert.match(by['tool-refusal'].note, /up 100%/)
  assert.equal(by['wrong-blocks'].value, '—')
  assert.match(by['wrong-blocks'].note, /false-positive rate/)
  const none = Object.fromEntries(healthTiles(firings({ total: 0, blocks: 0 }), null, '24h').map(t => [t.key, t]))
  assert.equal(none['block-rate'].value, '—')
  assert.match(none['block-rate'].sub, /No guard action in the last 24 hours/)
  assert.equal(none['tool-refusal'].value, '—')
  assert.match(none['tool-refusal'].sub, /Could not be read/)
  const down = Object.fromEntries(healthTiles({ available: false }, { available: false }, '24h').map(t => [t.key, t]))
  assert.equal(down.runs.value, '—')
})
