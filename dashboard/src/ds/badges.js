// StatusBadge tones and a token's status (spec 7.6: a token expiring within 14 days shows `expiring`); a tool's access
// (slice 2 spec 7.2: `allowed` or `withheld`); a budget (slice 4 spec 7.3: `ok`, `warning`, `exceeded`, `blocked`,
// `unknown`, `none`).

export const STATUSES = ['active', 'archived', 'revoked', 'expired', 'expiring', 'disabled', 'pending', 'allowed', 'withheld',
  'ok', 'warning', 'exceeded', 'blocked', 'unknown', 'none', 'stale', 'error', 'never',
  'approved', 'quarantined', 'drift']
export const EXPIRING_DAYS = 14

const TONES = {
  active: 'success', archived: 'neutral', revoked: 'danger', expired: 'danger', expiring: 'warning',
  disabled: 'neutral', pending: 'info', allowed: 'success', withheld: 'danger',
  ok: 'success', warning: 'warning', exceeded: 'danger', blocked: 'danger', unknown: 'neutral', none: 'neutral',
  stale: 'warning', error: 'danger', never: 'neutral',  // a connector's sync status
  approved: 'success', quarantined: 'danger',  // an MCP gateway server
  drift: 'warning',  // a gateway reconciliation window (ok | drift | unknown)
}

// 'success' | 'warning' | 'danger' | 'info' | 'neutral' (an unknown status is neutral).
export function badgeTone(status) {
  return Object.hasOwn(TONES, status) ? TONES[status] : 'neutral'
}

function ms(t) {
  if (t instanceof Date) return t.getTime()
  if (typeof t === 'number') return t < 1e12 ? t * 1000 : t  // epoch seconds or milliseconds
  if (typeof t === 'string') return Date.parse(t)
  return NaN
}

// token: {expires_at (ISO string, Date or epoch), revoked_at | revoked}. No readable expiry reads as active.
export function tokenStatus(token, now = Date.now()) {
  if (!token) return 'active'
  if (token.revoked_at || token.revoked === true) return 'revoked'
  const at = ms(token.expires_at)
  const t = ms(now)
  if (!Number.isFinite(at) || !Number.isFinite(t)) return 'active'
  if (at <= t) return 'expired'
  if (at - t <= EXPIRING_DAYS * 86_400_000) return 'expiring'
  return 'active'
}
