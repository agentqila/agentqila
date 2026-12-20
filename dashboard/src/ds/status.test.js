import test from 'node:test'
import assert from 'node:assert/strict'
import { STATES, stateInfo, stateLabel, stateTone, stateAria, isHealthy, worstState, stateFromAge, liveState, liveLabel, LIVE_TOOLTIP, couldNotCheckText, mayClaimAllClear, failedSources, checkingSources } from './status.js'

test('the vocabulary is Measured | Estimated | Partial | Stale | Unavailable | Not permitted, each with label, tone and aria text', () => {
  assert.deepEqual(STATES, ['Measured', 'Estimated', 'Partial', 'Stale', 'Unavailable', 'Not permitted', 'Not applicable'])
  for (const s of STATES) {
    const i = stateInfo(s)
    assert.equal(i.label, s); assert.ok(i.tone && i.cls && i.aria.length > 8)
    assert.equal(stateLabel(s), s); assert.equal(stateTone(s), i.tone)
  }
  assert.match(stateAria('Stale', 'Proxy'), /^Proxy: stale/)
  assert.equal(stateInfo('bogus').label, 'Unavailable')   // never guessed
  assert.equal(stateInfo(undefined).label, 'Unavailable')
})

test('isHealthy: only Measured and Estimated; missing, stale, partial, unavailable, not permitted never are', () => {
  assert.deepEqual(STATES.filter(isHealthy), ['Measured', 'Estimated'])
  assert.equal(isHealthy('bogus'), false); assert.equal(isHealthy(undefined), false)
})

test('worstState and stateFromAge', () => {
  assert.equal(worstState(['Measured', 'Stale', 'Estimated']), 'Stale')
  assert.equal(worstState(['Measured', 'Unavailable']), 'Unavailable')
  assert.equal(worstState([]), 'Unavailable')
  assert.equal(stateFromAge(10, 60), 'Measured'); assert.equal(stateFromAge(61, 60), 'Stale'); assert.equal(stateFromAge(null, 60), 'Unavailable')
})

test('the live-event connection reads "Live updates: ...", never Offline alone', () => {
  assert.equal(liveLabel(true, true), 'Live updates: connected')
  assert.equal(liveLabel(false, true), 'Live updates: reconnecting')
  assert.equal(liveLabel(false, false), 'Live updates: disconnected')
  assert.equal(liveState(true, false), 'connected')
  for (const c of [true, false]) for (const e of [true, false]) assert.doesNotMatch(liveLabel(c, e), /Offline/i)
  assert.equal(LIVE_TOOLTIP, 'The live event stream to this page; proxy, enforcement and recording health are separate')
})

test('empty-state rule: "No action needed" is impossible while a source failed or is still loading', () => {
  const good = [{ name: 'approvals', state: 'Measured' }, { name: 'guard', state: 'Estimated' }]
  assert.equal(mayClaimAllClear(good), true); assert.equal(couldNotCheckText(good), '')
  assert.equal(mayClaimAllClear(undefined), true)   // a list with no sources keeps its own empty text
  for (const bad of ['Unavailable', 'Stale', 'Partial', 'Not permitted']) assert.equal(mayClaimAllClear([...good, { name: 'x', state: bad }]), false, bad)
  assert.equal(mayClaimAllClear([...good, { name: 'x', state: 'loading' }]), false)
  assert.equal(couldNotCheckText([{ name: 'approvals', state: 'Unavailable' }, { name: 'guard', state: 'Unavailable' }, { name: 'ok', state: 'Measured' }]), 'Could not check: approvals (unavailable), guard (unavailable)')
  assert.equal(couldNotCheckText([{ name: 'approvals', state: 'Not permitted' }]), 'Could not check: approvals (not permitted)')
  assert.deepEqual(failedSources([{ name: 'a', state: 'loading' }]), []); assert.deepEqual(checkingSources([{ name: 'a', state: 'loading' }]).map(s => s.name), ['a'])
})
