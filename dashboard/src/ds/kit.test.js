import test from 'node:test'
import assert from 'node:assert/strict'
import { guideModel } from './guide.js'
import { rankItems, visibleItems, applyAction, loadState, saveState, SNOOZE_MS, storageKey } from './attention.js'
import { direction, directionText, compare, compareText, enoughData, markerIndexes, bandState, selectPercentiles, cacheHitSeries, splitPeriods } from './trend.js'
import { heatLevel, heatStyle } from './heat.js'
import { heldBadge, debugItemVisible } from './sidebarNav.js'
import { capRows, nextShown } from './viewCap.js'

test('guide: healthy or no action says no action needed; denied is disabled with a reason', () => {
  const a = { label: 'Open Quality', to: '/quality' }
  assert.equal(guideModel({ answers: 'x', action: a, healthy: true }).label, 'No action needed')
  assert.equal(guideModel({ answers: 'x' }).kind, 'none')
  assert.deepEqual(guideModel({ action: a }).to, '/quality')
  const d = guideModel({ action: a, allowed: false })
  assert.equal(d.kind, 'denied'); assert.equal(d.to, ''); assert.ok(d.reason)
})

test('attention: ranked by severity then order; done/dismiss hide, snooze hides for a day', () => {
  const items = [{ id: 'a', severity: 'low' }, { id: 'b', severity: 'high' }, { id: 'c', severity: 'medium' }, { id: 'd', severity: 'high' }, null]
  assert.deepEqual(rankItems(items).map(i => i.id), ['b', 'd', 'c', 'a'])
  let st = applyAction({}, 'b', 'done')
  st = applyAction(st, 'c', 'snoozed', 1000)
  st = applyAction(st, 'a', 'dismissed')
  assert.deepEqual(visibleItems(items, st, 2000).map(i => i.id), ['d'])
  assert.deepEqual(visibleItems(items, st, 1000 + SNOOZE_MS).map(i => i.id), ['d', 'c'])
  assert.deepEqual(visibleItems(items, applyAction(st, 'b', 'reopen'), 2000).map(i => i.id), ['b', 'd'])
})

test('attention: storage failures never throw', () => {
  const broken = { getItem() { throw new Error('x') }, setItem() { throw new Error('x') } }
  const K = storageKey('u', 'w')
  assert.deepEqual(loadState(broken, K), {}); assert.equal(saveState(broken, K, {}), false)
  const mem = new Map(); const ok = { getItem: k => mem.get(k) ?? null, setItem: (k, v) => mem.set(k, v) }
  saveState(ok, K, { a: { status: 'done' } }); assert.deepEqual(loadState(ok, K), { a: { status: 'done' } })
  mem.set(K, '[1]'); assert.deepEqual(loadState(ok, K), {})
})

test('trend: direction depends on which way is better; short series need data', () => {
  assert.equal(direction([1, 2]), 'needs data')
  assert.equal(direction([1, 1, 2, 2]), 'improving')
  assert.equal(direction([1, 1, 2, 2], { higherIsBetter: false }), 'worsening')
  assert.equal(direction([10, 10, 10.1, 10]), 'flat')
  assert.equal(directionText('needs data'), 'Needs data')
  assert.equal(enoughData(24), false); assert.equal(enoughData(168), true)
})

test('trend: compare, markers, band, percentiles, cache series, halves', () => {
  assert.deepEqual(compare(110, 100), { abs: 10, pct: 10 })
  assert.equal(compare(1, 0).pct, null); assert.equal(compare(null, 1), null)
  assert.equal(compareText(compare(90, 100)), '−10 (−10.0%)')
  assert.equal(compareText(null), 'no comparison')
  const pts = [{ t: 10 }, { t: 20 }, { t: 30 }]
  assert.deepEqual(markerIndexes(pts, [{ t: 20, label: 'deploy' }, { t: 99 }]).map(m => m.index), [1])
  assert.equal(bandState(5, { high: 4 }), 'above'); assert.equal(bandState(1, { low: 2, high: 4 }), 'below')
  assert.equal(bandState(3, { low: 2, high: 4 }), 'inside'); assert.equal(bandState(3, null), null)
  assert.deepEqual(selectPercentiles(['p99', 'p50']), ['p50', 'p99'])
  assert.deepEqual(cacheHitSeries([{ cache_read: 3, cache_write: 0, uncached_input: 1 }, { cache_read: 0, cache_write: 0, uncached_input: 0 }]), [0.75])
  assert.deepEqual(splitPeriods([1, 2, 3, 4, 5]), { previous: [1, 2], current: [3, 4, 5] })
})

test('heat: level 0-4 with a legend entry per level', () => {
  assert.deepEqual([0, 1, 25, 26, 50, 100].map(v => heatLevel(v, 100)), [0, 1, 1, 2, 2, 4])
  assert.equal(heatLevel(NaN, 100), 0); assert.equal(heatLevel(5, 0), 0)
  assert.equal(heatStyle(9).level, 4); assert.equal(heatStyle(-1).level, 0)
})

test('sidebar and view cap', () => {
  assert.equal(heldBadge('ok', [{}, {}]), '2 held'); assert.equal(heldBadge('ok', []), null); assert.equal(heldBadge('off', [{}]), null)
  assert.equal(debugItemVisible('ok'), true); assert.equal(debugItemVisible('off'), false)
  // the proxy's reported state (sources) decides when known, even when the forwarding poll says otherwise
  assert.equal(debugItemVisible('off', true), true); assert.equal(debugItemVisible('ok', false), false); assert.equal(debugItemVisible('ok', null), true)
  const c = capRows(Array.from({ length: 250 }, (_, i) => i)); assert.equal(c.rows.length, 100); assert.equal(c.hidden, 150)
  assert.equal(nextShown(100), 200); assert.deepEqual(capRows(null), { rows: [], hidden: 0 })
})

import { capGroups } from './viewCap.js'
test('capGroups keeps display order and counts what is hidden', () => {
  const g = [{ turn: 2, agents: [{ run_id: 'a', requests: [1, 2, 3] }] }, { turn: 1, agents: [{ run_id: 'a', requests: [4, 5] }, { run_id: 'b', requests: [6] }] }]
  const r = capGroups(g, 4)
  assert.equal(r.hidden, 2); assert.deepEqual(r.groups.map(x => x.agents.map(a => a.requests)), [[[1, 2, 3]], [[4]]])
  assert.equal(capGroups(g, 100).hidden, 0); assert.deepEqual(capGroups(null), { groups: [], hidden: 0 })
})

import { overviewAttention } from './overviewAttention.js'
test('overview attention is built from existing signals only', () => {
  assert.deepEqual(overviewAttention({}), [])
  const items = overviewAttention({ data: { cache: { misses: 2, miss_cost_usd: 3 }, evaluation: { calls: 10, coverage_pct: 20 }, safety: { errors: 1 } },
    guardSummary: { blocks: 1, warnings: 4 }, alerts: [{}], held: [{}, {}] })
  assert.deepEqual(items.map(i => i.detector), ['held', 'guard-blocks', 'quality-drift', 'cache-misses', 'low-coverage', 'pipeline-errors'])
  assert.ok(items.every(i => i.id.startsWith(i.detector + ':') && i.id.length > i.detector.length + 1 && i.category && 'evidence' in i), 'an id is never a bare category')
  assert.ok(items.every(i => i.action && i.action.to))
  assert.equal(overviewAttention({ data: { evaluation: { calls: 0, coverage_pct: 0 } } }).length, 0)
})

const DAY = 864e5
const NOW = Date.parse('2026-11-07T12:00:00Z')
const req = (id, daysOld) => ({ id, status: 'pending_review', events: [{ action: 'submitted', at: (NOW - daysOld * DAY) / 1000 }] })
test('overview attention: pending approvals present, absent, failed', () => {
  assert.equal(overviewAttention({ approvals: { requests: [] }, now: NOW }).length, 0)
  assert.equal(overviewAttention({ now: NOW }).length, 0)  // not loaded yet: no item
  const two = overviewAttention({ approvals: { requests: [req('a', 1), req('b', 2)] }, now: NOW }).filter(i => i.detector === 'pending-approvals')
  assert.deepEqual(two.map(i => i.id), ['pending-approvals:b', 'pending-approvals:a'])  // one item per request, oldest first
  assert.ok(two.every(i => i.severity === 'medium'))
  assert.match(two[0].title, /^Approval pending: b/)
  assert.equal(two[0].action.to, '/guard/approvals?id=b')
  const failed = overviewAttention({ approvals: { error: 'HTTP 500' }, now: NOW })
  assert.deepEqual(failed.map(i => i.detector), ['approvals-unknown'])
  assert.match(failed[0].title, /could not be read/)
  assert.equal(failed[0].severity, 'low')
  const nb = overviewAttention({ approvals: { backend: { connected: false }, requests: [] }, now: NOW })
  assert.deepEqual(nb.map(i => i.detector), ['approvals-unknown'])
  assert.equal(nb[0].title, 'No approvals backend connected: pending approvals cannot be listed')
  assert.equal(nb[0].severity, 'low')
  assert.deepEqual(overviewAttention({ approvals: { denied: true }, now: NOW }), [])  // not permitted is not an alert
  assert.equal(overviewAttention({ approvals: { backend: { connected: true }, requests: [req('a', 1)] }, now: NOW })[0].id, 'pending-approvals:a')
})
test('overview attention: an approval older than 3 days is high; one pending deep-links to it', () => {
  const old = overviewAttention({ approvals: { requests: [req('a', 1), req('b', 4)] }, now: NOW }).filter(i => i.detector === 'pending-approvals')
  assert.deepEqual(old.map(i => [i.id, i.severity]), [['pending-approvals:b', 'high'], ['pending-approvals:a', 'medium']])
  const one = overviewAttention({ approvals: { requests: [req('apr 7', 0.5)] }, now: NOW }).find(i => i.detector === 'pending-approvals')
  assert.match(one.title, /^Approval pending: apr 7/)
  assert.equal(one.action.to, '/guard/approvals?id=apr%207')
})
test('overview attention: Guard blocks are informational (rules working)', () => {
  const b = overviewAttention({ guardSummary: { blocks: 3 } }).find(i => i.detector === 'guard-blocks')
  assert.equal(b.severity, 'low')
  assert.match(b.title, /3 requests blocked by Guard this week \(rules working\)/)
})
