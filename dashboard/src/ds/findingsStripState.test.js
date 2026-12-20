import test from 'node:test'
import assert from 'node:assert/strict'
import { stateItems, withState, STRIP_ACTIONS } from './findingsStripState.js'

const f = (key, severity, extra = {}) => ({ key, severity, title: key, evidence: [], ...extra })
const list = [f('guard.rule_idle:r1', 'high', { occurrences: 20 }), f('tools.fail_rate:Read', 'medium', { occurrences: 9 }), f('bad key with spaces', 'low')]

test('state items: valid keys only, evidence is the occurrence stamp (a change reopens on the server)', () => {
  assert.deepEqual(stateItems(list), [{ id: 'guard.rule_idle:r1', evidence: '20' }, { id: 'tools.fail_rate:Read', evidence: '9' }])
  assert.deepEqual(stateItems(null), [])
})

test('server state: handled findings leave the strip and are counted; others carry their annotation', () => {
  const states = {
    'guard.rule_idle:r1': { status: 'acknowledged', owner: 'ana', reason: '', version: 2 },
    'tools.fail_rate:Read': { status: 'fixed', reason: 'schema fixed', version: 1 },
  }
  const v = withState(list, { source: 'server', states }, Date.now())
  assert.deepEqual(v.findings.map((x) => x.key), ['guard.rule_idle:r1', 'bad key with spaces'])
  assert.equal(v.findings[0].annotation, 'Acknowledged · Owner ana')
  assert.equal(v.findings[0].stateful, true)
  assert.equal(v.findings[1].stateful, false, 'an invalid key cannot carry server state')
  assert.equal(v.handled, 1)
  assert.equal(v.note, '')
})

test('a snooze that ran out shows again; server unavailable: everything open, with the note, no actions', () => {
  const past = { 'guard.rule_idle:r1': { status: 'snoozed', until: 1000, version: 1 } }
  assert.equal(withState(list, { source: 'server', states: past }, 5000).findings.length, 3)
  const local = withState(list, { source: 'local', states: {} }, 5000)
  assert.equal(local.findings.length, 3); assert.equal(local.actions, false)
  assert.match(local.note, /Workflow state unavailable/)
  assert.equal(withState(list, { source: 'loading', states: {} }).actions, false)
})

test('the strip offers acknowledge and snooze (1 day) only', () => {
  assert.deepEqual(STRIP_ACTIONS.map((a) => a.action), ['ack', 'snooze'])
  const s = STRIP_ACTIONS.find((a) => a.action === 'snooze').opts(1000)
  assert.equal(s.until, 1000 + 24 * 3600e3)
})

test('a finding with a request in flight is marked pending (its buttons are disabled: no double submit)', () => {
  const v = withState(list, { source: 'server', states: {} }, Date.now(), new Set(['guard.rule_idle:r1']))
  assert.equal(v.findings[0].pending, true)
  assert.equal(v.findings[1].pending, false)
  assert.equal(withState(list, { source: 'server', states: {} }).findings[0].pending, false)
})
