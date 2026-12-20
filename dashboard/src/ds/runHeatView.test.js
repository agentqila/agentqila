import test from 'node:test'
import assert from 'node:assert/strict'
import { buildHeat } from './runHeat.js'
import { HEAT_HINT, bucketHead, cellDetail, drillText, heatHeadline, heatLegend, heatTotals, heldRowIds, legendTitle, rowTotal, spanText } from './runHeatView.js'

const A = '11111111-1111-1111-1111-111111111111'
const B = '22222222-2222-2222-2222-222222222222'
const agents = [{ run_id: A, kind: 'main', running: true }, { run_id: B, kind: 'sub', name: 'Explore 1' }]
const at = (iso, o) => ({ run_id: A, created_at: iso, cost_usd: 1.5, ...o })
const requests = [at('2026-10-28T08:00:00Z'), at('2026-10-28T08:01:00Z', { warned: true }), { run_id: B, created_at: '2026-10-30T18:00:00Z', cost_usd: 2, error: true },
  { run_id: B, created_at: '2026-10-30T18:01:00Z', cost_usd: 2, blocked: true }, { run_id: B, created_at: '2026-10-30T18:02:00Z', cost_usd: 2 }]

test('span text: seconds, minutes, hours', () => {
  assert.equal(spanText(40000), '40 s'); assert.equal(spanText(12 * 60000), '12 min'); assert.equal(spanText(200 * 60000), '3 h 20 min'); assert.equal(spanText(81 * 3600000), '81 h'); assert.equal(spanText(0), '0 s')
})

test('totals: cost, warnings (warned or blocked), errors, agents with activity, busiest cell', () => {
  const t = heatTotals(buildHeat(requests, agents))
  assert.equal(t.requests, 5); assert.equal(t.cost, 9); assert.equal(t.warnings, 2); assert.equal(t.errors, 1); assert.equal(t.agents, 2)
  assert.equal(t.busiest.cell.activity, 3); assert.equal(t.busiest.row.id, B)
})

test('headline from real totals; held clause only when the live list could be read', () => {
  const h = buildHeat(requests, agents)
  const s = heatHeadline(h, { heldNow: 4 })
  assert.match(s, /^\$9.00 over \d+ h by 2 agents\. 2 warnings, 1 error, 4 requests held in debug mode\. Busiest window: Explore 1, /)
  assert.ok(!/held in debug/.test(heatHeadline(h, { heldNow: null })))
  assert.match(heatHeadline(h, { heldNow: 1 }), /1 request held/)
  assert.equal(heatHeadline(buildHeat([], agents)), 'No requests recorded for this run yet.')
})

test('row total: counts, or money for cost', () => {
  const h = buildHeat(requests, agents)
  assert.equal(rowTotal(h.rows[0], 'activity'), '2'); assert.equal(rowTotal(h.rows[1], 'cost'), '$6.00'); assert.equal(rowTotal(h.rows[0], 'warnings'), '1')
})

test('bucket head: time of day, date at the first column and where the day changes', () => {
  const h = buildHeat(requests, agents)
  const heads = h.buckets.map((_, i) => bucketHead(h.buckets, i))
  assert.ok(heads[0].date); assert.ok(heads.every((x) => /\d\d:\d\d/.test(x.time)))
  const same = buildHeat([at('2026-10-28T08:00:00Z'), at('2026-10-28T09:00:00Z')], agents)
  assert.equal(bucketHead(same.buckets, 0).date, '')
})

test('legend: five levels with words, level 4 carries the real maximum, title names the unit', () => {
  const l = heatLegend('activity', buildHeat(requests, agents))
  assert.equal(l.length, 5); assert.equal(l[0].text, 'none'); assert.match(l[4].text, /very high \(3\)/)
  assert.match(heatLegend('cost', buildHeat(requests, agents))[4].text, /\$/)
  assert.equal(legendTitle('warnings'), 'Level, by warnings'); assert.equal(legendTitle('cost'), 'Level, by cost')
  assert.equal(heatLegend('activity', null)[4].text, 'very high')
})

test('cell detail and drill text', () => {
  const h = buildHeat(requests, agents)
  const d = cellDetail(h.rows[0], h.rows[0].cells[0])
  assert.match(d.head, /^main \(live\)|^main,/); assert.match(d.body, /2 requests, \$3\.00, 1 warning, 0 errors\./)
  assert.equal(drillText(h.rows[1]), 'Open turns for Explore 1, this window →'); assert.equal(drillText(null), 'Open all turns →')
  assert.match(HEAT_HINT, /busiest cell/)
})

test('held row ids from the live list', () => {
  const s = heldRowIds([{ run_id: A }, { run_id: A }, {}, null, { run_id: B }])
  assert.deepEqual([...s].sort(), [A, B]); assert.equal(heldRowIds(undefined).size, 0)
})
