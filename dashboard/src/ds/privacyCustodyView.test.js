import test from 'node:test'
import assert from 'node:assert/strict'
import * as v from './privacyCustodyView.js'

const FUTURE = '2099-01-01T00:00:00Z'
const R = (o = {}) => ({ id: 'r1', requested_by: 'alice', reason: 'incident 4711 review', subject_pseudonym: 'abcdef0123456789', status: 'requested', created_at: '2026-11-14T00:00:00Z', expires_at: FUTURE, released_at: null, expired: false, approvers: [], ...o })
const CUST = ['privacy_reident_approve', 'privacy_reident_request']

test('approve shows only to a custodian who is not the requester', () => {
  assert.equal(v.requestRows([R()], { me: 'bob', permissions: CUST })[0].canApprove, true)
  assert.equal(v.requestRows([R()], { me: 'Alice ', permissions: CUST })[0].canApprove, false, 'the requester, even with another spelling')
  assert.equal(v.requestRows([R()], { me: 'bob', permissions: ['privacy_reident_request'] })[0].canApprove, false, 'not a custodian')
  assert.equal(v.requestRows([R()], { me: 'bob', permissions: null })[0].canApprove, false)
  assert.equal(v.requestRows([R()], { me: '', permissions: CUST })[0].canApprove, false, 'unknown caller')
  assert.equal(v.requestRows([R({ approvers: ['bob'] })], { me: 'bob', permissions: CUST })[0].canApprove, false, 'already approved')
})

test('an expired request shows as expired and cannot be approved', () => {
  const [a] = v.requestRows([R({ expired: true })], { me: 'bob', permissions: CUST })
  assert.equal(a.state, 'expired'); assert.equal(a.statusLabel, 'Expired'); assert.equal(a.canApprove, false)
  const [b] = v.requestRows([R({ expired: undefined, expires_at: '2000-01-01T00:00:00Z' })], { me: 'bob', permissions: CUST })
  assert.equal(b.expired, true)
  assert.equal(v.requestRows([R({ status: 'approved', approvers: ['x', 'y'] })], { me: 'bob', permissions: CUST })[0].statusLabel, 'Approved')
})

test('no row carries an account name; the requester is you or another account', () => {
  const rows = v.requestRows([R({ approvers: ['carol'] }), R({ id: 'r2', requested_by: 'bob' })], { me: 'bob', permissions: CUST })
  assert.equal(rows[0].requestedBy, 'another account'); assert.equal(rows[1].requestedBy, 'you')
  assert.doesNotMatch(JSON.stringify(rows), /alice|carol/)
  assert.equal(rows[0].progress, '1 of 2 approvals')
})

test('request form pre-check and body; copy never says anonymous', () => {
  assert.ok(v.requestProblem('Alice', 'a long enough reason'))
  assert.ok(v.requestProblem('abcdef0123456789', 'short'))
  assert.equal(v.requestProblem('abcdef0123456789', 'a long enough reason'), null)
  assert.deepEqual(v.requestBody(' abcdef0123456789 ', ' why now ok '), { pseudonym: 'abcdef0123456789', reason: 'why now ok' })
  assert.doesNotMatch([v.CUSTODY_NOTE, v.REASON_NOTE, v.errorText('expired')].join(' '), /anonym/i)
  assert.match(v.errorText('self_approval'), /cannot approve/)
})
