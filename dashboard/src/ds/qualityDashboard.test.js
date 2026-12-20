// Quality > Dashboard model (plan 2026-11-12-quality-dashboard): tab order and groups, capability parity, tiles and trust labels.
import test from 'node:test'
import assert from 'node:assert/strict'
import { QUALITY_GROUPS, QUALITY_TAB_ORDER, groupOf, dashboardTiles, dashboardState, trustOf, periodDelta, TRUST } from './qualityDashboard.js'
import { HUB_TABS, tabCapability, hubPathRule } from './hubTabs.js'
import { tabFromLocation, tabHref } from './pageTabs.js'

test('tab order: Quality keeps only the observed tabs; the offline tabs are the Offline evaluation page', () => {
  assert.deepEqual(QUALITY_TAB_ORDER, ['dashboard', 'reliability', 'checks'])
  assert.deepEqual(QUALITY_GROUPS.map((g) => g.label), ['Observed'])
  assert.deepEqual([...QUALITY_TAB_ORDER].sort(), Object.keys(HUB_TABS.quality).filter((k) => k !== 'results').sort())
  assert.deepEqual(Object.keys(HUB_TABS['offline-eval']), ['overview', 'probes', 'datasets', 'review', 'setups', 'runs'])
  for (const t of Object.keys(HUB_TABS['offline-eval'])) assert.equal(groupOf(t), '', `${t} is not a Quality tab any more`)
  assert.equal(groupOf('dashboard'), 'Observed')
})

test('dashboard capability equals results; old URLs still name their tabs', () => {
  assert.deepEqual(tabCapability('quality', 'dashboard'), tabCapability('quality', 'dashboard'))
  assert.deepEqual(hubPathRule('/quality/dashboard'), { anyOf: ['ui:evaluation'] })
  for (const id of ['checks', 'reliability']) {
    assert.equal(tabFromLocation({ mode: 'path', base: '/quality', pathname: `/quality/${id}` }), id)
  }
  for (const id of ['overview', 'probes', 'datasets', 'review', 'setups', 'runs']) {
    assert.equal(tabFromLocation({ mode: 'path', base: '/offline-eval', pathname: `/offline-eval/${id}` }), id)
  }
  assert.equal(tabHref({ mode: 'path', base: '/quality', id: 'dashboard', defaultId: 'dashboard' }), '/quality')
  assert.equal(tabHref({ mode: 'path', base: '/offline-eval', id: 'overview', defaultId: 'overview' }), '/offline-eval')
  assert.equal(tabHref({ mode: 'path', base: '/offline-eval', id: 'setups', defaultId: 'overview' }), '/offline-eval/setups')
})

const ok = (data) => ({ data, error: '', loading: false })
const EV = { scored: 40, calls: 50, coverage_pct: 80, avg_score: 0.8, kinds: { deterministic: 40, judge: 0 } }
const REL = { requests: 100, failed: 2, ok_pct: 98, error_pct: 2 }
const TR = { points: [{ t: 1, n: 5, value: 0.7 }, { t: 2, n: 5, value: 0.9 }] }
const OV = { status: 200, loading: false, data: { datasets: { count: 1 }, calibration: { min_labels: 10, groups: [{ judge_model: 'm', metric: 'x', rubric_version: 1, n: 30, status: 'judge_ok' }] } } }

test('tiles: each links to its detail tab and carries a trust label', () => {
  const t = dashboardTiles({ ev: ok(EV), al: ok([]), tr: ok(TR), rel: ok(REL), err: ok(null), overview: OV })
  assert.deepEqual(t.map((x) => [x.id, x.tab]), [['scored', 'dashboard'], ['score', 'dashboard'], ['failures', 'reliability'], ['drift', 'checks'], ['calibration', 'checks']])
  for (const x of t) assert.ok(TRUST.includes(x.trust), x.id)
  const by = Object.fromEntries(t.map((x) => [x.id, x]))
  assert.equal(by.scored.trust, 'measured')
  assert.equal(by.score.trust, 'partial') // 10 calls unscored
  assert.match(by.score.sub, /up 20 pts, later half vs earlier half of the window/)
  assert.equal(by.failures.value, '2%')
  assert.equal(by.calibration.trust, 'measured')
  const full = dashboardTiles({ ev: ok({ ...EV, calls: 40 }), al: ok([]), rel: ok(REL), overview: { status: 503, loading: false, data: { error: 'needs the database' } } })
  assert.equal(full.find((x) => x.id === 'score').trust, 'estimated')
  assert.equal(full.find((x) => x.id === 'calibration').trust, 'unavailable')
  const stale = dashboardTiles({ ev: { ...ok(EV), refreshError: 'x' }, rel: { data: null, error: 'boom' } })
  assert.equal(stale[0].trust, 'stale')
  assert.equal(stale.find((x) => x.id === 'failures').trust, 'unavailable')
})

test('state: loading, error, empty, ready; helpers', () => {
  assert.equal(dashboardState({ ev: { loading: true }, rel: { loading: true } }), 'loading')
  assert.equal(dashboardState({ ev: { data: null, error: 'x' }, rel: { data: null, error: 'y' } }), 'error')
  assert.equal(dashboardState({ ev: ok({ scored: 0, calls: 0 }), rel: ok({ requests: 0 }) }), 'empty')
  assert.equal(dashboardState({ ev: ok(EV), rel: ok(REL) }), 'ready')
  assert.equal(trustOf(null), 'unavailable')
  assert.equal(periodDelta({ points: [{ t: 1, value: 1 }] }), null)
})

test('labels say what is computed: halves trend, drift alerts with unit, no previous-period claim', async () => {
  const { HALVES, TREND_TIP } = await import('./qualityDashboard.js')
  const al = ok([{ agent_id: 'a' }, { agent_id: 'a' }, { agent_id: 'b' }])
  const t = dashboardTiles({ ev: ok(EV), al, tr: ok(TR), rel: ok(REL), err: ok({ points: [{ t: 1, value: 4 }, { t: 2, value: 2 }] }), overview: OV })
  const by = Object.fromEntries(t.map((x) => [x.id, x]))
  assert.deepEqual(t.map((x) => x.label), ['Scored calls', 'Average score', 'Request failure rate', 'Drift alerts', 'Judges calibrated'])
  assert.equal(by.drift.value, '3 alerts')
  assert.equal(by.drift.sub, 'on 2 agents')
  assert.match(by.drift.tip, /only flagged signal/)
  // earlier half mean 4, later half mean 2: the stated computation
  assert.equal(by.failures.sub, `down 2.0 pts, ${HALVES}`)
  assert.match(TREND_TIP, /later half .* earlier half/)
  for (const x of t) { assert.ok(!/previous period/.test(x.sub), x.id); assert.ok(x.tip, x.id) }
})
