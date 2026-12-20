// SSO sign-in's pure parts. The provider callback redirects to `/#/sso?code=<exchange code>`; the page POSTs that code
// to /api/auth/oidc/exchange (the HttpOnly bind cookie travels with it) for the same body as a password sign-in.
const CODE = /^[A-Za-z0-9_-]{8,256}$/

// The exchange code in a URL hash ('#/sso?code=...'); '' when the hash is anything else.
export function ssoCodeFromHash(hash) {
  const m = /^#\/sso\?(.*)$/.exec(String(hash ?? ''))
  if (!m) return ''
  const code = new URLSearchParams(m[1]).get('code') || ''
  return CODE.test(code) ? code : ''
}

// Read the code and remove it from the address bar at once (before any request), so it is not kept in history or
// sent in a Referer. A malformed `#/sso` hash is cleared too. `loc` and `hist` default to the window's.
let held = ''
export function takeSsoCode(loc = globalThis.location, hist = globalThis.history) {
  if (held) return held
  const hash = String(loc.hash || '')
  if (!/^#\/sso(\?|$)/.test(hash)) return ''
  held = ssoCodeFromHash(hash)
  hist.replaceState(null, '', loc.pathname + loc.search)
  return held
}

export function releaseSsoCode() { held = '' }

// The button label on the sign-in page, from GET /api/auth/sso. null when SSO is off or the answer is unusable.
export function ssoButton(status) {
  if (!status || status.enabled !== true) return null
  const name = typeof status.provider_name === 'string' && status.provider_name.trim() ? status.provider_name.trim() : 'SSO'
  return { label: `Sign in with ${name}`, href: '/auth/oidc/start' }
}

// What the exchange answer means: {user, token} or {error}.
export function exchangeResult(status, body) {
  if (status === 200 && body && typeof body.token === 'string' && body.token && typeof body.username === 'string') {
    return { token: body.token, user: { username: body.username, role: body.role } }
  }
  const msg = body && typeof body.error === 'string' ? body.error : ''
  return { error: msg || 'Sign-in could not be completed. Start again.' }
}
