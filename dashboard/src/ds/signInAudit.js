// Admin, Audit, "Sign-ins": the rows of GET /api/auth/audit ({timestamp (epoch seconds), username, action, resource,
// detail, ip}). The server reads them from the audit log in the database, so they survive a restart; without a database it
// answers from memory (events since the dashboard started) and the page cannot tell, so the note names both.

export const SIGN_IN_NOTE = 'Sign-ins, failed attempts and lockouts from the audit log. They are kept in the database, so a restart keeps them. Without a database only events since this dashboard started are listed. Passwords are never recorded.'

const WORDS = {
  login: 'Signed in', login_failed: 'Failed sign-in', logout: 'Signed out', sso_login: 'Signed in with SSO',
  login_rate_limited: 'Locked out (too many attempts)', password_login_refused_sso: 'Password refused (SSO is on)',
  break_glass_login: 'Break-glass sign-in', sso_failed: 'SSO sign-in failed', mfa_success: 'Second factor accepted', mfa_failed: 'Second factor failed', mfa_lockout: 'Locked out (second factor)',
}

/** Display rows, newest first as the server sends them. A row without a usable time keeps its place with no time. */
export function signInRows(list) {
  return (Array.isArray(list) ? list : []).map((e, i) => {
    const t = typeof e.timestamp === 'number' && Number.isFinite(e.timestamp) ? e.timestamp * 1000 : null
    const action = String(e.action || '')
    return {
      key: `${i}|${action}|${e.timestamp}`, when: t === null ? null : new Date(t).toISOString(),
      who: String(e.username || ''), action, word: WORDS[action] || action,
      failed: /fail|denied|refus|rate_limited|lockout/i.test(action) || /fail|denied|refus/i.test(String(e.detail || '')),
      ip: String(e.ip || ''), detail: String(e.detail || ''),
    }
  })
}
