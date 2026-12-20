import test from 'node:test'
import assert from 'node:assert/strict'
import { runChipModel } from './runChip.js'
import { anomalyRows } from './anomaliesLive.js'

test('a run id gives a chip that links to the run; no id or an unsafe one gives none', () => {
  const m = runChipModel('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa')
  assert.equal(m.to, '/runs/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'); assert.equal(m.short, 'aaaaaaaa'); assert.match(m.label, /^Open run /)
  for (const bad of [null, undefined, '', '  ', 'a/b', '../x', 'x y', 7]) assert.equal(runChipModel(bad), null, String(bad))
})

test('Anomalies rows carry the detection\'s run, else its incident\'s, else none (an empty state, not an error)', () => {
  const dets = [{ id: 1, series: 'cost_per_run', scope: 'a/b', window_start: 1, observed: 2, baseline: 1, incident_id: 7, run_id: 'r-1' },
    { id: 2, series: 'guard_blocks', scope: 'all', window_start: 1, observed: 2, baseline: 1, incident_id: 7 },
    { id: 3, series: 'guard_blocks', scope: 'all', window_start: 2, observed: 2, baseline: 1, incident_id: null }]
  const rows = anomalyRows(dets, [{ id: 7, number: 'INC-7', status: 'open', run_id: 'r-9', summary: {} }])
  assert.deepEqual(rows.map(r => r.runId), ['r-1', 'r-9', null])
})
