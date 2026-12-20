import test from 'node:test'
import assert from 'node:assert/strict'
import { draftOf, isDirty, settingBody, settingRow } from './guardSettingsView.js'

const S = { scope: 'session_usd', label: 'Session spend', unit: 'usd', warn: 5, block: 20, enabled: true, custom: false, default: { warn: 5, block: 20, enabled: true } }

test('a row shows values and defaults in the unit it is measured in', () => {
  const r = settingRow(S)
  assert.equal(r.text.warn, '$5.00'); assert.equal(r.text.defBlock, '$20.00'); assert.equal(r.unit, 'US dollars'); assert.equal(r.custom, false)
  assert.equal(settingRow({ ...S, unit: 'turns', warn: null, block: 40 }).text.warn, 'off')
})

test('the body: blank switches a level off, non-numbers and block below warn are refused here', () => {
  assert.deepEqual(settingBody({ warn: '3', block: '', enabled: true }), { body: { warn: 3, block: null, enabled: true } })
  assert.match(settingBody({ warn: 'abc', block: '1' }).error, /Warn must be a number/)
  assert.match(settingBody({ warn: '10', block: '2' }).error, /at least warn/)
  assert.equal(settingBody({ warn: '1', block: '2', enabled: false }).body.enabled, false)
})

test('dirty only when the body differs from the row', () => {
  const r = settingRow(S)
  assert.equal(isDirty(r, draftOf(r)), false)
  assert.equal(isDirty(r, { ...draftOf(r), warn: '6' }), true)
  assert.equal(isDirty(r, { ...draftOf(r), warn: 'x' }), true)
})
