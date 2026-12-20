import test from 'node:test'
import assert from 'node:assert/strict'
import { SWITCHES, formFromPolicy, isDirty, policyFromForm, summary } from './responsesPolicy.js'

test("the two switches carry the server's values (RA12, RA15)", () => {
  assert.deepEqual(SWITCHES.map(s => [s.key, s.off, s.on]), [['server_history', 'allow', 'refuse'], ['store', 'allow', 'no_store']])
})

test('the form is a boolean per switch and the body spells both out', () => {
  assert.deepEqual(formFromPolicy(null), { server_history: false, store: false })
  assert.deepEqual(formFromPolicy({ server_history: 'refuse', store: 'allow' }), { server_history: true, store: false })
  assert.deepEqual(policyFromForm({ server_history: true, store: true }), { server_history: 'refuse', store: 'no_store' })
  assert.deepEqual(policyFromForm({}), { server_history: 'allow', store: 'allow' })
  assert.deepEqual(policyFromForm(formFromPolicy({ server_history: 'refuse', store: 'no_store' })), { server_history: 'refuse', store: 'no_store' })
})

test('an unknown value reads as the permissive choice, never as a switch turned on', () => {
  assert.deepEqual(formFromPolicy({ server_history: 'yes', store: 1 }), { server_history: false, store: false })
})

test('dirty only when a switch differs from the saved policy', () => {
  const saved = { server_history: 'refuse', store: 'allow' }
  assert.equal(isDirty(saved, formFromPolicy(saved)), false)
  assert.equal(isDirty(saved, { server_history: true, store: true }), true)
  assert.equal(isDirty(null, { server_history: false, store: false }), false)
})

test('the summary says what the saved policy does', () => {
  assert.match(summary(null), /both switches off/)
  assert.match(summary({ server_history: 'refuse' }), /provider-held history are refused/)
  assert.match(summary({ server_history: 'refuse', store: 'no_store' }), /not stored by the provider/)
})
