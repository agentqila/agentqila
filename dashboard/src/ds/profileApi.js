// Calls of the Profile page. Thin: the server (and the Rust core behind it) decides; each call returns {ok, status, body}.
import { apiFetch, setAuthToken } from '../api'

async function call(method, path, body, opts = {}) {
  const res = await apiFetch(path, {
    method, keepSession: opts.keepSession === true,
    headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  let parsed = null
  try { parsed = await res.json() } catch { parsed = null }
  return { ok: res.ok, status: res.status, body: parsed }
}

export const profileApi = {
  get: () => call('GET', '/api/profile', undefined, { keepSession: true }),
  save: (patch) => call('PATCH', '/api/profile', patch),
  // A wrong current password answers 403, not 401: the session stays (keepSession is moot there, but a 401 here is a real sign-out).
  changePassword: async (current_password, new_password) => {
    const r = await call('POST', '/api/profile/password', { current_password, new_password })
    if (r.ok && r.body && r.body.token) setAuthToken(r.body.token)  // the old session ended with the change; this browser carries on
    return r
  },
  endOthers: async () => {
    const r = await call('POST', '/api/profile/sessions/end-others')
    if (r.ok && r.body && r.body.token) setAuthToken(r.body.token)
    return r
  },
  adminView: (username) => call('GET', `/api/admin/users/${encodeURIComponent(username)}/profile`, undefined, { keepSession: true }),
}
