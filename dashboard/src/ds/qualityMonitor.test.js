import test from 'node:test'
import assert from 'node:assert/strict'
import { featureModel, metricRow, pct, pts, fmtWhen, historyRow, STATE_INFO } from './qualityMonitor.js'

const metric = (o = {}) => ({
  name: 'rework', n_main: 400, n_base: 400, enough: true, worse: true, gates: true,
  main_ci: [0.35, 0.45], base_ci: [0.07, 0.13],
  cmp: { rate_a: 0.4, rate_b: 0.1, delta_pts: 30, ci_lo_pts: 24, ci_hi_pts: 36, p_worse: 0 }, ...o,
})

test('formats rates and points', () => {
  assert.equal(pct(0.1234), '12.3%')
  assert.equal(pct(undefined), '-')
  assert.equal(pts(5), '+5.0 pts')
  assert.equal(pts(-2.25), '-2.3 pts')
  assert.equal(fmtWhen(0), 'never')
  assert.match(fmtWhen(1700000000), /^Nov 1[45], 2023, \d{1,2}:\d{2} (AM|PM) \S+$/, 'the viewer zone is named')
})

test('a metric with too little data shows no delta and says what it needs', () => {
  const r = metricRow(metric({ enough: false, worse: false, n_main: 20 }), 200)
  assert.equal(r.delta, 'not enough data')
  assert.equal(r.need, 'needs 200 on each side')
  assert.equal(r.nMain, 20)
})

test('a worse metric carries its interval and sample sizes', () => {
  const r = metricRow(metric(), 200)
  assert.equal(r.main, '40.0%')
  assert.equal(r.base, '10.0%')
  assert.equal(r.delta, '+30.0 pts')
  assert.equal(r.deltaCi, '+24.0 pts to +36.0 pts')
  assert.equal(r.mainCi, '35.0% to 45.0%')
  assert.ok(r.worse && r.nMain === 400 && r.nBase === 400)
})

test('tripped feature offers the re-enable and shows the reason and time', () => {
  const m = featureModel({
    feature: 'stale_truncate', state: 'tripped', canary_pct: 5, min_calls: 200, max_delta_pts: 5,
    arms: { MAIN: { calls: 400 }, CANARY: { calls: 400 } }, comparison: { verdict: 'worse', metrics: [metric()] },
    trip: { reason: 'rework_worse', at: 1700000000 }, last_evaluated_at: 1700000100, history: [],
  })
  assert.equal(m.canReenable, true)
  assert.equal(m.stateLabel, 'Tripped (off)')
  assert.equal(m.trip.reason, 'rework_worse')
  assert.equal(m.canary, '5% of conversations')
  assert.match(m.verdict, /worse/)
  assert.equal(m.title, 'Stale-result truncation')
})

test('off feature has no canary and no re-enable; missing data is null', () => {
  const m = featureModel({ feature: 'stale_truncate', state: 'off', canary_pct: 5, min_calls: 200, arms: {}, comparison: { verdict: 'not_enough_data', metrics: [] } })
  assert.equal(m.canary, 'n/a')
  assert.equal(m.canReenable, false)
  assert.match(m.verdict, /Not enough data/)
  assert.equal(featureModel(null), null)
  assert.ok(STATE_INFO.shadow.hint.length > 10)
})

test('history rows: last 14 newest first, a loss is flagged, a run without a key says not run', () => {
  const h = Array.from({ length: 20 }, (_, i) => ({ date: `2026-11-${String(i + 1).padStart(2, '0')}`, status: i === 19 ? 'loss' : 'ok', offline_gate: 'pass', real: { ran: false } }))
  const m = featureModel({ feature: 'stale_truncate', state: 'on', canary_pct: 5, min_calls: 200, arms: {}, comparison: {}, history: h })
  assert.equal(m.history.length, 14)
  assert.equal(m.history[0].date, '2026-11-20')
  assert.equal(m.history[0].bad, true)
  assert.equal(historyRow({ date: 'd', status: 'ok', real: { ran: true, verdict: 'safe', spend_usd: 0.12 } }).spend, '$0.12')
  assert.equal(m.history[1].real, 'not run')
})
