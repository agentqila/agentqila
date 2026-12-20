import test from 'node:test'
import assert from 'node:assert/strict'
import { runStateModel, OPS_VIEWS } from './runState.js'

test('possibly stalled names the threshold, basis and missing telemetry', () => {
  const m = runStateModel({ state: 'possibly_stalled', cause: 'tool_over_limit', basis: 'inferred', confidence: 'low',
    age_s: 600, threshold: { value_s: 300, rule: 'tool_min' }, severity: 'critical', missing: ['heartbeat', 'wait_events'] })
  assert.equal(m.label, 'Possibly stalled')
  assert.equal(m.tone, 'bad')
  assert.equal(m.basis, 'inferred')
  assert.match(m.detail, /tool call over its limit/)
  assert.match(m.detail, /10 min/)
  assert.match(m.detail, /expected <= 5 min \(rule: tool_min\)/)
  assert.match(m.detail, /host heartbeat is unavailable/i)
})

test('waiting and running states read plainly, unknowns are honest', () => {
  assert.equal(runStateModel({ state: 'waiting_approval', basis: 'observed', age_s: 90 }).label, 'Waiting for approval')
  assert.equal(runStateModel({ state: 'waiting_approval', basis: 'observed', age_s: 90 }).tone, 'warn')
  assert.equal(runStateModel({ state: 'generating', basis: 'inferred', age_s: 30 }).tone, 'ok')
  assert.match(runStateModel({ state: 'generating', basis: 'inferred', age_s: 30 }).detail, /inferred/)
  assert.equal(runStateModel({ state: 'ended_unknown', basis: 'inferred' }).label, 'Ended (no terminal event)')
  const u = runStateModel({ state: 'unknown' })
  assert.equal(u.label, 'Unknown')
  assert.equal(u.detail.includes('—') || u.detail.includes('no '), true)
  assert.equal(runStateModel({ state: 'something-new' }).label, 'Unknown')
  assert.equal(runStateModel(null), null)
})

test('the views are the route views in order', () => {
  assert.deepEqual(OPS_VIEWS.map(v => v.id), ['needs-me', 'waiting', 'stalled', 'all'])
})
