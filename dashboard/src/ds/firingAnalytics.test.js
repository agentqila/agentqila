import test from 'node:test'
import assert from 'node:assert/strict'
import { runsUrl, trace, changeText, analyticsModel, analyticsGuide, seriesRows, ruleStrip } from './firingAnalytics.js'

const R = i => `00000000-0000-4000-8000-${String(i).padStart(12, '0')}`
const D = {
  unit: 'day', total: { count: 6, enforce: 4, shadow: 2, previous: 2, unlinked: 1, runs: 3, run_ids: [R(1), R(2), R(3)] },
  top_rules: [{ rule_id: 'builtin.loop', name: 'Loop', count: 3, enforce: 3, shadow: 0, share_pct: 50, unlinked: 0, runs: 2, run_ids: [R(1), R(2)], previous: 2, change_pct: 50 },
    { rule_id: 'custom.nort', name: 'custom.nort', count: 1, enforce: 1, shadow: 0, share_pct: 16.7, unlinked: 1, runs: 0, run_ids: [], previous: 0, change_pct: null }],
  shadow_only_rules: [{ rule_id: 'custom.pii', name: 'PII', count: 2, enforce: 0, shadow: 2, share_pct: 33.3, unlinked: 0, runs: 2, run_ids: [R(2), R(3)], previous: 0, change_pct: null }],
  never_fired_rules: ['builtin.idle'],
  by_action: [{ key: 'warn', count: 2, enforce: 2, shadow: 0, share_pct: 33.3, unlinked: 0, runs: 1, run_ids: [R(1)] }],
  by_mode: [], by_trigger: [], by_client: [], by_model: [], by_namespace: [],
  series: [{ bucket: '2026-11-01T00:00:00', count: 1, enforce: 1, shadow: 0, unlinked: 0, runs: 1, run_ids: [R(1)] }, { bucket: '2026-11-02T00:00:00', count: 4, enforce: 3, shadow: 1, unlinked: 1, runs: 2, run_ids: [R(2)] }],
  top_runs: [{ run_id: R(1), count: 2, enforce: 2, shadow: 0, client: 'codex' }],
  by_tool: { recorded: false, reason: 'tool not stored' }, false_positive: { recorded: false, reason: 'no ack mark' },
}

test('firingAnalytics: runs links cap at 50 ids and are empty without ids', () => {
  const ids = Array.from({ length: 80 }, (_, i) => R(i))
  assert.equal(runsUrl(ids, '24h').split('ids=')[1].split(',').length, 50)
  assert.equal(runsUrl([], '7d'), '')
  assert.equal(runsUrl([R(1)], 'bogus'), `/runs?window=7d&ids=${R(1)}`)
})

test('firingAnalytics: every row links to runs or says overall total', () => {
  const m = analyticsModel(D, '7d')
  for (const r of [...m.topRules, ...m.shadowOnly, ...m.groups[0].rows, ...m.series]) {
    assert.ok(r.trace.url.startsWith('/runs?') || /overall total/.test(r.trace.text), JSON.stringify(r))
  }
  assert.equal(m.topRules[0].trace.url, `/runs?window=7d&ids=${R(1)},${R(2)}`)
  assert.match(m.topRules[1].trace.text, /overall total: 1 firing with no run/)
  assert.match(trace(D.series[1], '7d').text, /2 runs \+ 1 firing with no run \(overall total\)/)
  assert.match(m.total.trace.text, /3 runs/)
})

test('firingAnalytics: change text uses the server percent; shares are the server strings', () => {
  assert.equal(changeText(D.top_rules[0]), 'up 50% (2 before)')
  assert.equal(changeText(D.top_rules[1]), 'new (none in the window before)')
  assert.equal(changeText({ previous: 4, change_pct: -25 }), 'down 25% (4 before)')
  assert.equal(changeText({ previous: 4, change_pct: 0 }), 'same as the window before (4)')
  const m = analyticsModel(D, '7d')
  assert.equal(m.topRules[0].share, '50%'); assert.equal(m.topRules[0].split, '3 enforce · 0 shadow')
})

test('firingAnalytics: unrecorded dimensions carry the server reason, candidates are listed', () => {
  const m = analyticsModel(D, '7d')
  assert.equal(m.tool, 'tool not stored'); assert.equal(m.falsePositive, 'no ack mark')
  assert.equal(analyticsModel({ ...D, by_tool: { recorded: true }, false_positive: undefined }, '7d').tool, '')
  assert.deepEqual(m.shadowOnly.map(r => r.id), ['custom.pii']); assert.deepEqual(m.neverFired.map(r => r.id), ['builtin.idle'])
  assert.equal(analyticsModel(null, '7d'), null); assert.equal(analyticsModel({}, '7d'), null)
})

test('firingAnalytics: series labels follow the unit, bar height is relative to the busiest bucket', () => {
  const s = seriesRows(D.series, 'day', '7d')
  assert.deepEqual(s.map(b => [b.label, b.h]), [['11-01', 25], ['11-02', 100]])
  assert.equal(seriesRows([{ bucket: '2026-11-02T13:00:00', count: 0 }], 'hour', '24h')[0].label, '13:00')
  assert.equal(seriesRows([], 'day', '7d').length, 0)
})

test('firingAnalytics: guide asks to review shadow rules only when there are some; the rule strip is one line', () => {
  assert.equal(analyticsGuide(analyticsModel(D, '7d')).action.to, '/guard')
  assert.equal(analyticsGuide(analyticsModel({ ...D, shadow_only_rules: [] }, '7d')).healthy, true)
  assert.match(ruleStrip(D, '7d').text, /^6 in 7d \(4 enforce · 2 shadow\); 2 in the window before$/)
  assert.equal(ruleStrip(null), null)
})
