import test from 'node:test'
import assert from 'node:assert/strict'
import { signInRows } from './signInAudit.js'

test('rows get readable words, an ISO time and a failed flag; junk input gives an empty list', () => {
  const rows = signInRows([{ timestamp: 1700000000, username: 'ana', action: 'login', resource: '/api/auth/login', detail: '', ip: '10.0.0.1' },
    { timestamp: 'x', username: 'bob', action: 'login_failed', detail: 'bad password', ip: '' }])
  assert.equal(rows[0].word, 'Signed in'); assert.equal(rows[0].when, '2023-11-14T22:13:20.000Z'); assert.equal(rows[0].failed, false)
  assert.equal(rows[1].word, 'Failed sign-in'); assert.equal(rows[1].when, null); assert.equal(rows[1].failed, true)
  assert.deepEqual(signInRows(null), [])
  assert.deepEqual(signInRows({ error: 1 }), [])
})

test('lockouts and refusals read as failures with their own words', () => {
  const rows = signInRows([{ timestamp: 1, username: 'x', action: 'login_rate_limited' }, { timestamp: 2, username: 'x', action: 'password_login_refused_sso' }, { timestamp: 3, username: 'x', action: 'break_glass_login' }])
  assert.deepEqual(rows.map(r => r.failed), [true, true, false])
  assert.match(rows[0].word, /Locked out/)
})
