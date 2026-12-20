import test from 'node:test'
import assert from 'node:assert/strict'
import { EXPIRING_DAYS, STATUSES, badgeTone, tokenStatus } from './badges.js'

test('every status has a tone; an unknown one is neutral', () => {
  assert.deepEqual(STATUSES, ['active', 'archived', 'revoked', 'expired', 'expiring', 'disabled', 'pending', 'allowed',
    'withheld', 'ok', 'warning', 'exceeded', 'blocked', 'unknown', 'none', 'stale', 'error', 'never', 'approved', 'quarantined', 'drift'])
  assert.deepEqual(['stale', 'error', 'never'].map(badgeTone), ['warning', 'danger', 'neutral'])
  assert.equal(badgeTone('ok'), 'success')
  assert.equal(badgeTone('warning'), 'warning')
  assert.equal(badgeTone('exceeded'), 'danger')
  assert.equal(badgeTone('blocked'), 'danger')
  assert.equal(badgeTone('unknown'), 'neutral')
  assert.equal(badgeTone('none'), 'neutral')
  assert.equal(badgeTone('active'), 'success')
  assert.equal(badgeTone('expiring'), 'warning')
  assert.equal(badgeTone('revoked'), 'danger')
  assert.equal(badgeTone('expired'), 'danger')
  assert.equal(badgeTone('pending'), 'info')
  assert.equal(badgeTone('archived'), 'neutral')
  assert.equal(badgeTone('allowed'), 'success')
  assert.equal(badgeTone('withheld'), 'danger')
  assert.equal(badgeTone('disabled'), 'neutral')
  assert.equal(badgeTone('weird'), 'neutral')
  assert.equal(badgeTone(undefined), 'neutral')
  assert.equal(badgeTone('toString'), 'neutral')
})

test('a token is revoked, expired, expiring within 14 days, or active', () => {
  const now = Date.parse('2026-10-18T12:00:00Z')
  const day = 86_400_000
  assert.equal(EXPIRING_DAYS, 14)
  assert.equal(tokenStatus({ expires_at: '2027-01-16T00:00:00Z' }, now), 'active')
  assert.equal(tokenStatus({ expires_at: new Date(now + 14 * day).toISOString() }, now), 'expiring')
  assert.equal(tokenStatus({ expires_at: new Date(now + 15 * day).toISOString() }, now), 'active')
  assert.equal(tokenStatus({ expires_at: '2026-10-26T00:00:00Z' }, now), 'expiring')
  assert.equal(tokenStatus({ expires_at: '2026-08-30T00:00:00Z' }, now), 'expired')
  assert.equal(tokenStatus({ expires_at: new Date(now).toISOString() }, now), 'expired', 'at the instant: expired')
  assert.equal(tokenStatus({ expires_at: (now + day) / 1000 }, now), 'expiring', 'epoch seconds')
  assert.equal(tokenStatus({ expires_at: '2027-01-16T00:00:00Z', revoked_at: '2026-10-01T00:00:00Z' }, now), 'revoked')
  assert.equal(tokenStatus({ expires_at: '2026-08-30T00:00:00Z', revoked: true }, now), 'revoked', 'revoked wins over expired')
  assert.equal(tokenStatus({ expires_at: '2027-01-16T00:00:00Z' }, new Date(now)), 'active', 'now as a Date')
})
