import test from 'node:test'
import assert from 'node:assert/strict'
import { anomalyRows, filterAnomalies, viewCounts, scopeOptions, factorText, scopeAgent, anomalyHeadline } from './anomaliesLive.js'

const inc = [{ id: 1, number: 'INC-1', status: 'open', severity: 'suspected', summary: { unit: 'usd' } }, { id: 2, number: 'INC-2', status: 'resolved', summary: {} }]
const det = [
  { id: 10, series: 'cost_per_run', scope: 'cli/coder', window_start: 100, observed: 6, baseline: 2, incident_id: 1 },
  { id: 11, series: 'guard_blocks', scope: 'all', window_start: 90, observed: 5, baseline: 0, incident_id: 2 },
  { id: 12, series: 'guard_blocks', scope: 'all', window_start: 80, observed: 5, baseline: 1, incident_id: null, suppressed_by: 3 },
]

test('rows join the incident and compute the factor only with a baseline', () => {
  const r = anomalyRows(det, inc)
  assert.equal(r[0].factor, 3); assert.equal(r[0].unit, 'usd'); assert.equal(r[0].incident, 'INC-1')
  assert.equal(r[1].factor, null); assert.equal(r[2].status, 'suppressed')
})

test('views and scope filters', () => {
  const r = anomalyRows(det, inc)
  assert.equal(filterAnomalies(r, 'unresolved', '').length, 1)
  assert.equal(filterAnomalies(r, 'all', 'all').length, 2)
  assert.deepEqual(viewCounts(r).map(v => v.count), [1, 1, 0, 1, 1, 3])
  assert.deepEqual(scopeOptions(r), ['all-scopes', 'all', 'cli/coder'])
})

test('wording helpers', () => {
  assert.equal(factorText(3), '3.0x'); assert.equal(factorText(null), '')
  assert.equal(scopeAgent('cli/coder').to, '/runs?agent=coder'); assert.equal(scopeAgent('all'), null)
  assert.match(anomalyHeadline({ on: false }, []), /Detector off/)
  assert.match(anomalyHeadline({ on: true, has_history: false, why_not_running: 'Not enough history yet' }, []), /Not enough/)
  assert.equal(anomalyHeadline({ on: true, has_history: true, watching: ['a', 'b'] }, []), 'Detector on, watching 2 measures, nothing unusual.')
  assert.match(anomalyHeadline({ on: true, has_history: true, watching: ['a'] }, anomalyRows(det, inc)), /1 unresolved anomaly; watching 1 measure/)
})
