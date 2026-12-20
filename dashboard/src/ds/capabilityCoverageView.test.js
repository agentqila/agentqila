import test from 'node:test'
import assert from 'node:assert/strict'
import { ANGLE_LABEL, STATE_LABEL, reasonText, totalText, matrixRows, trendSummary, filterOptions } from './capabilityCoverageView.js'

const REASONS = ['evidence', 'no_activity', 'no_evidence', 'off', 'bypass_recorded', 'not_configured', 'provider_unsupported',
  'loop_not_visible', 'guard_not_visible', 'incomplete', 'not_applicable']

test('totalText', () => {
  assert.equal(totalText({ covered: 12, gap: 6, not_supported: 2, pct: 66.7, status: 'ok' }), '12 of 18 (67%) · 2 not supported')
  assert.equal(totalText({ covered: 12, gap: 6, not_supported: 0, pct: 66.7, status: 'ok' }), '12 of 18 (67%)')
  assert.equal(totalText({ status: 'no_data' }), 'No data')
  assert.equal(totalText(undefined), 'No data')
})

test('reasonText covers the closed set and never throws', () => {
  assert.match(reasonText('provider_unsupported', 'compression'), /provider/i)
  for (const c of REASONS) for (const [a] of ANGLE_LABEL) assert.ok(reasonText(c, a).length > 0, `${c}/${a}`)
  assert.ok(reasonText('made_up', 'finops').length > 0)
  assert.ok(reasonText(undefined, undefined).length > 0)
})

test('labels', () => {
  assert.equal(ANGLE_LABEL.length, 9)
  assert.deepEqual(ANGLE_LABEL[0], ['observability', 'Observability'])
  assert.equal(STATE_LABEL.not_supported, 'Not supported')
})

test('matrixRows', () => {
  assert.deepEqual(matrixRows(undefined), [])
  assert.deepEqual(matrixRows({ subjects: 5 }), [])
  const rows = matrixRows({ subjects: [{ kind: 'tool', id: 't1', cells: { compression: { state: 'not_applicable', reason: 'not_applicable' }, audit: { state: 'weird' } } }] })
  assert.equal(rows.length, 1)
  assert.equal(rows[0].cells.length, 9)
  assert.equal(rows[0].cells[3].angle, 'compression')
  assert.equal(rows[0].cells[3].state, 'not_applicable')
  assert.equal(rows[0].cells[0].state, 'not_applicable')  // missing cell
  assert.equal(rows[0].cells[6].state, 'not_applicable')  // unknown state
  assert.equal(rows[0].cells[3].stateLabel, 'Not applicable')
})

test('trendSummary', () => {
  assert.equal(trendSummary([], 'audit'), 'No trend yet')
  assert.equal(trendSummary([{ day: '2026-12-01', angle: 'audit', pct: 50 }], 'audit'), 'No trend yet')
  const t = [{ day: '2026-11-19', angle: 'audit', pct: 50 }, { day: '2026-12-01', angle: 'audit', pct: 55 }, { day: '2026-12-01', angle: 'finops', pct: 1 }]
  assert.equal(trendSummary(t, 'audit'), 'Up 5 points over 12 days')
  assert.match(trendSummary([{ day: '2026-12-01', angle: 'a', pct: 60 }, { day: '2026-12-03', angle: 'a', pct: 50 }], 'a'), /^Down 10 points/)
  assert.match(trendSummary([{ day: '2026-12-01', angle: 'a', pct: 60 }, { day: '2026-12-03', angle: 'a', pct: 60 }], 'a'), /^No change/)
})

test('filterOptions', () => {
  const o = filterOptions({ subjects: [{ application_id: 'a1', application_name: 'A', mode: 'embedded', department: 'x' }, { application_id: 'a1', application_name: 'A', mode: 'proxy', department: '' }] })
  assert.deepEqual(o.application, [{ value: 'a1', label: 'A' }])
  assert.deepEqual(o.mode, ['embedded', 'proxy'])
  assert.deepEqual(o.department, ['x'])
  assert.deepEqual(filterOptions(null), { application: [], mode: [], department: [] })
})

test('totalText never rounds to a misleading 100% or 0%', () => {
  assert.equal(totalText({ covered: 249, gap: 1, not_supported: 0, pct: 99.6, status: 'ok' }), '249 of 250 (99%)')
  assert.equal(totalText({ covered: 1, gap: 249, not_supported: 0, pct: 0.4, status: 'ok' }), '1 of 250 (1%)')
  assert.equal(totalText({ covered: 250, gap: 0, not_supported: 0, pct: 100, status: 'ok' }), '250 of 250 (100%)')
  assert.equal(totalText({ status: 'no_data', not_supported: 3 }), 'No data · 3 not supported')
})

test('trendSummary sorts unordered rows and ignores a null pct', () => {
  const t = [{ day: '2026-12-03', angle: 'a', pct: 70 }, { day: '2026-12-02', angle: 'a', pct: null }, { day: '2026-12-01', angle: 'a', pct: 60 }]
  assert.equal(trendSummary(t, 'a'), 'Up 10 points over 2 days')
})
