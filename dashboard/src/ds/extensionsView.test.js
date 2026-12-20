import test from 'node:test'
import assert from 'node:assert/strict'
import { actionsFor, integrityChip, parseManifestText, refusalLine, requestLine, riskLine, scopeChoices, statusChip } from './extensionsView.js'

test('status chips and buttons follow the status', () => {
  assert.deepEqual(statusChip({ status: 'enabled' }), { tone: 'ok', text: 'Enabled' })
  assert.equal(statusChip({ status: 'killed' }).tone, 'warn')
  assert.equal(statusChip({}).text, 'Unknown')
  const a = s => actionsFor({ status: s })
  assert.deepEqual([a('installed').review, a('installed').enable], [true, false], 'review before enable')
  assert.equal(a('reviewed').enable, true)
  assert.deepEqual([a('enabled').disable, a('enabled').kill], [true, true])
  assert.deepEqual([a('killed').unkill, a('killed').kill, a('killed').enable], [true, false, false])
  assert.equal(a('removed').remove, false)
})

test('integrity is always labelled, unsigned included', () => {
  assert.equal(integrityChip({ integrity: { signature: 'trusted' } }).tone, 'ok')
  assert.equal(integrityChip({ integrity: { signature: 'unsigned' } }).text, 'Unsigned')
  assert.equal(integrityChip({ integrity: { signature: 'invalid' } }).tone, 'warn')
  assert.equal(integrityChip({}).text, 'Unsigned')
})

test('scopes: only the install on a local one', () => {
  assert.deepEqual(scopeChoices(false), ['instance'])
  assert.deepEqual(scopeChoices(true), ['instance', 'org', 'department', 'workspace'])
})

test('risk line counts risky permissions', () => {
  assert.match(riskLine({ permissions: [] }), /no permissions/)
  assert.match(riskLine({ permissions: [{ risky: false }] }), /1 permission, none risky/)
  assert.match(riskLine({ permissions: [{ risky: true }, { risky: false }] }), /2 permissions, 1 risky.*second administrator/)
})

test('requests read as sentences', () => {
  assert.match(requestLine({ state: 'pending', requested_by: 'ann', extension_id: 'acme.x', scope_kind: 'org', scope_id: 'o1' }), /ann asked to enable acme.x for org o1; waiting/)
  assert.match(requestLine({ state: 'rejected', decided_by: 'bob', extension_id: 'acme.x', scope_kind: 'system', scope_id: '' }), /bob rejected enabling acme.x for this install/)
})

test('manifest text parsing never throws and says what is wrong', () => {
  assert.ok(parseManifestText('{"id": "a.b"}').manifest)
  assert.match(parseManifestText('').error, /Paste/)
  assert.match(parseManifestText('[1]').error, /object/)
  assert.match(parseManifestText('{nope').error, /not valid JSON/)
})

test('refusals use the server words first, then a plain table', () => {
  assert.equal(refusalLine({ message: 'Review first.', error: 'not_reviewed' }), 'Review first.')
  assert.match(refusalLine({ error: 'feature_off' }), /switched off/)
  assert.match(refusalLine({ error: 'weird' }), /Refused \(weird\)/)
  assert.equal(refusalLine(null), 'The request failed.')
})
