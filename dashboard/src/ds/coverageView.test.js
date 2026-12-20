// Enforcement coverage view helpers: they only WORD what the Rust core decided. Honesty pins (Review Focus 2): no traffic is never 0% or
// 100%, an unmeasured bypass is never a zero, a day without calls is a gap in the trend, not a zero.
import test from 'node:test'
import assert from 'node:assert/strict'
import * as V from './coverageView.js'

const G = over => ({ key: 'app_1', name: 'Support bot', status: 'meets', calls: 100, governed: 97, coverage_pct: 97, attested_pct: 90, week_over_week: 1.5,
  bypass: { measured: true, count: 2, note: null }, degraded: 1, unsigned: 0, unknown: 0, breakdown: { by_kind: { bypass: 2, degraded: 1, unsigned: 0, unknown: 0 }, by_label: { bypass: { 'bypass:api.example/v1:fw': 2 }, degraded: { 'degraded:control_plane_outage': 1 } } },
  series: [{ day: '2026-11-20', coverage_pct: 96 }, { day: '2026-11-21', coverage_pct: null }, { day: '2026-11-22', coverage_pct: 98 }], target: { target_pct: 95, min_calls: 10, window_days: 3, margin_pct: 2, alerts_on: false }, ...over })

test('statusChip: one word per server status, never colour alone', () => {
  assert.deepEqual(V.statusChip(G()), { text: 'Meets target', tone: 'ok' })
  assert.equal(V.statusChip(G({ status: 'below' })).text, 'Below target')
  assert.equal(V.statusChip(G({ status: 'no_traffic' })).text, 'No traffic')
  assert.equal(V.statusChip(G({ status: 'no_target' })).text, 'No target set')
  assert.equal(V.statusChip({ status: 'new_status' }).text, 'Unknown')   // an unrecognised status is shown as unknown, not as meeting
})

test('pctText: a missing figure is "No traffic", never 0% or 100%', () => {
  assert.equal(V.pctText(null), 'No traffic')
  assert.equal(V.pctText(undefined), 'No traffic')
  assert.equal(V.pctText(97), '97.0%')
  assert.equal(V.pctText(0), '0.0%')   // a real zero (calls, none governed) stays a zero
})

test('bypassText: "Not measured" when the tripwire is not reporting, the count otherwise', () => {
  assert.equal(V.bypassText(G()), '2')
  assert.equal(V.bypassText(G({ bypass: { measured: false, count: null, note: 'not measured: no egress tripwire report for this application' } })), 'Not measured')
  assert.match(V.bypassNote(G({ bypass: { measured: false, count: null, note: 'not measured: x' } })), /not measured/)
  assert.equal(V.bypassNote(G()), '')
})

test('sortGroups: below target first, then lowest coverage, no traffic last; input untouched', () => {
  const a = G({ key: 'a', coverage_pct: 99 }), b = G({ key: 'b', coverage_pct: 80, status: 'below' }), c = G({ key: 'c', coverage_pct: null, status: 'no_traffic' }), d = G({ key: 'd', coverage_pct: 90 })
  const input = [a, c, d, b]
  assert.deepEqual(V.sortGroups(input).map(g => g.key), ['b', 'd', 'a', 'c'])
  assert.deepEqual(input.map(g => g.key), ['a', 'c', 'd', 'b'])
})

test('trendPoints: a day without calls is a gap, not a zero', () => {
  assert.deepEqual(V.trendPoints(G()).map(p => p.pct), [96, 98])
  assert.match(V.trendSummary(G()), /2 days with calls, from 96\.0% on 2026-11-20 to 98\.0% on 2026-11-22/)
  assert.match(V.trendSummary(G({ series: [] })), /Not enough days/)
})

test('wowText and targetLine: words only when the server sent figures', () => {
  assert.equal(V.wowText(G()), 'Up 1.5 points on the week before')
  assert.equal(V.wowText(G({ week_over_week: -2 })), 'Down 2.0 points on the week before')
  assert.equal(V.wowText(G({ week_over_week: null })), '')
  assert.match(V.targetLine(G()), /Target 95% · alerts off/)
  assert.equal(V.targetLine(G({ target: null })), '')   // targets default to none
})

test('breakdownRows and labelRows: the bypass row says Not measured when it is; labels largest first', () => {
  assert.equal(V.breakdownRows(G({ bypass: { measured: false, count: null } })).find(r => r.kind === 'bypass').count, 'Not measured')
  assert.equal(V.breakdownRows(G()).find(r => r.kind === 'degraded').count, '1')
  assert.deepEqual(V.labelRows(G()).map(r => r.count), [2, 1])
})

test('failureView: switched off, missing, denied and failed are different words; only a failure offers Retry', () => {
  assert.equal(V.failureView(404, { error: 'coverage_disabled' }).kind, 'disabled')
  assert.equal(V.failureView(404, { error: 'application_not_found' }).kind, 'missing')
  assert.equal(V.failureView(403, {}).kind, 'denied')
  assert.equal(V.failureView(503, { error: 'coverage_unavailable' }).kind, 'error')
  assert.equal(V.failureView(0, {}).retry, true)
  assert.equal(V.failureView(404, { error: 'coverage_disabled' }).retry, false)
})

test('targetBody and errorWords: numbers become numbers, blanks are left to the server defaults; refusals read as words', () => {
  const b = V.targetBody({ scope_kind: 'application', scope_id: 'app_1', target_pct: '95', min_calls: '', window_days: '3', margin_pct: '2', alerts_on: true })
  assert.deepEqual(b, { scope_kind: 'application', scope_id: 'app_1', target_pct: 95, alerts_on: true, window_days: 3, margin_pct: 2 })
  assert.equal(V.errorWords([{ field: 'target_pct', code: 'out_of_range' }]), 'Target is out of range')
  assert.match(V.errorWords([]), /refused/)
})

test('groupName: calls with no application are a named group, not a blank row', () => {
  assert.equal(V.groupName({ key: '' }), 'Calls with no application')
  assert.equal(V.groupName({ key: 'a', name: 'Billing' }), 'Billing')
  assert.equal(V.groupName({ key: 'a' }), 'a')
})
