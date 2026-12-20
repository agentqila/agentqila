import { ORG_DEFAULT, createScopeController, forgetScope, forgetWorkspace, loadScope, loadWorkspace, saveScope,
  saveWorkspace, scopedFetch } from './scopeState.js'

import { catalogScopeFor, isWidened, CATALOG_SCOPE_HEADER } from './ds/catalogScope.js'
import { swrStore } from './ds/swr.js'
import { clearSharedReads, contextKey } from './ds/sharedRead.js'
import { noteEpoch, noteRefusal, previewHeaders, resetRoleViewSession } from './ds/roleViewSession.js'
import { forgetLevel } from './ds/viewLevel.js'
import { setViewAsSession, storedViewAs } from './ds/viewAs.js'

export { isScopeChange, unlessScopeChanged } from './scopeState.js'

const API_BASE = ''  // same origin when served by FastAPI

// The selected scope for every API call (X-CC-Scope); changing it aborts what is in flight (scopeState.js).
export const scope = createScopeController(loadScope())
// Remembered answers (ds/swr.js) belong to one workspace and scope: any change of either drops all of them.
scope.subscribe(() => { swrStore.clear(); clearSharedReads() })

/** Who is asking and where, for ds/sharedRead.js keys: scope epoch, workspace, scope and a hash of the auth identity. */
export function readContextKey() {
  return contextKey({ epoch: scope.epoch, workspace: scope.workspace, scope: scope.scope, token: getAuthToken() || localStorage.getItem('cc_api_key') || (signedIn ? 'session' : '') })
}

export function setScope(id) {
  if (scope.change(id)) saveScope(id)
}

// The workspace of every API call (X-CC-Workspace), set from the URL in shared mode; never set in local mode, so
// local requests carry exactly the headers they did before. Switching aborts what is in flight and resets the scope.
export function setWorkspace(ws) {
  const first = scope.workspace === null
  if (!scope.changeWorkspace(ws)) return
  if (!ws) return
  saveWorkspace(ws)
  // Entering the first workspace of the page keeps the remembered scope (a reload); a switch starts at the top.
  if (first) scope.change(loadScope())
  else saveScope(ORG_DEFAULT)
}

// The level a data page is looked at from (X-CC-Level, view levels): set by the page's level switcher, sent only to the
// routes that honour it while that page is open (scopeState.js). Choosing aborts what is in flight and bumps the epoch.
export function setViewLevel(level, department = '') {
  return scope.changeLevel(level, department)
}

// View as (an org admin's read-only preview of a lower role; ds/viewAs.js, server view_as_api.py). Starting or ending it aborts
// what is in flight and bumps the epoch (scope.changeViewAs), so nothing answered as one role is shown under the other.
function endViewAsLocally() {
  setViewAsSession(null)
  scope.changeViewAs('')
  if (typeof window !== 'undefined') window.dispatchEvent(new Event('cc-view-as-ended'))
}

export async function startViewAs(target) {
  const res = await apiFetch('/api/me/view-as', { method: 'POST', keepSession: true, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(target) })
  const body = await res.json().catch(() => ({}))
  if (!res.ok || !body.session) throw new Error(({ org_admin_only: 'Only organization admins can view as another role.', role_above_own: 'You cannot view as a role above your own.',
    unknown_target: 'That role does not exist any more.', local_install: 'View as needs a shared install.' })[body.error] || 'Could not start the preview.')
  setViewAsSession(body)
  scope.changeViewAs(body.session)
  return body
}

export async function stopViewAs() {
  try { await apiFetch('/api/me/view-as', { method: 'DELETE', keepSession: true }) } catch { /* it ends on its own after 30 minutes */ }
  setViewAsSession(null)
  scope.changeViewAs('')
}

// After a reload: the tab remembers the session id; the server says whether it is still alive.
export async function restoreViewAs() {
  const s = storedViewAs()
  if (!s || scope.viewAs) return
  scope.changeViewAs(s.session)
  try {
    const res = await apiFetch('/api/me/view-as', { keepSession: true })
    const body = res.ok ? await res.json() : {}
    if (body.active) setViewAsSession({ ...s, ...body }); else endViewAsLocally()
  } catch (e) {
    if (!isScopeChange(e)) endViewAsLocally()
  }
}

export function currentWorkspace() {
  return scope.workspace
}

// The workspace to open an unprefixed URL in (shared mode), or null.
export function rememberedWorkspace() {
  return loadWorkspace()
}

export function setApiKey(key) {
  swrStore.clear()  // a different key may be a different principal: nothing remembered or in flight is kept
  clearSharedReads()
  localStorage.setItem('cc_api_key', key)
}

// The browser session is an HttpOnly cookie the server sets at sign-in: no script (and so no injected script) can read it, and the
// page keeps no copy on disk. The token a sign-in returns is held in memory only, for this tab; a reload relies on the cookie.
let sessionToken = ''
let signedIn = false  // the cookie session was confirmed (a sign-in, or /api/auth/me answered): a 401 then means signed out

export function setAuthToken(token) {
  swrStore.clear()  // a new sign-in may be a different user
  clearSharedReads()
  sessionToken = token || ''
  signedIn = true
  localStorage.removeItem('cc_auth_token')  // a token an older version stored on disk is gone for good
}

/** The page has a confirmed session (the cookie): /api/auth/me answered. Drops a legacy copy of the token from local storage. */
export function markSignedIn() {
  signedIn = true
  localStorage.removeItem('cc_auth_token')
}

// Back to the organization and forget the remembered choice (sign-out, or a different user signing in).
export function resetScope() {
  forgetScope()
  scope.change(ORG_DEFAULT)
}

export function clearAuth() {
  resetRoleViewSession()
  swrStore.clear()
  clearSharedReads()
  forgetWorkspace()
  forgetLevel()
  setViewAsSession(null)  // a preview never survives a sign-out
  scope.changeViewAs('')
  scope.changeWorkspace(null)
  resetScope()
  sessionToken = ''
  signedIn = false
  localStorage.removeItem('cc_auth_token')
  localStorage.removeItem('cc_api_key')
  fetch('/api/auth/logout', { method: 'POST' }).catch(() => {})  // also ends the live-stream cookie
}

export function getAuthToken() {
  return sessionToken || localStorage.getItem('cc_auth_token') || ''  // the legacy copy is read once to migrate it to the cookie
}

// options.keepSession: a 401 on this call is the page's own answer to handle (a feature the user may not use), not a signed-out
// session, so it does not clear the sign-in. Everything else about the call is unchanged.
export async function apiFetch(path, { keepSession = false, ...options } = {}) {
  const token = getAuthToken()
  const apiKey = localStorage.getItem('cc_api_key') || ''
  const headers = { ...options.headers, ...previewHeaders(options.method) }  // a previewed role (role-based views): reads only
  if (token) headers['Authorization'] = `Bearer ${token}`
  else if (apiKey) headers['Authorization'] = `Bearer ${apiKey}`
  else if (options.method && !['GET', 'HEAD', 'OPTIONS'].includes(String(options.method).toUpperCase())) headers['X-CC-CSRF'] = '1'  // a change by cookie must say so
  // a Context catalog page asks for its level (workspace of the URL, a department folder, or the organization); the server derives what it shows
  const cs = catalogScopeFor({ path, pathname: typeof window !== 'undefined' && window.location ? window.location.pathname : '', level: scope.level, department: scope.department, workspace: scope.workspace || '', widened: isWidened() })
  if (cs && (!options.method || options.method === 'GET')) headers[CATALOG_SCOPE_HEADER] = cs
  const res = await scopedFetch(scope, fetch, `${API_BASE}${path}`, { ...options, headers })
  // Role-based views: a moved auth epoch, or a 403 capability_required, means the person's access changed: the shell refetches its view.
  noteEpoch(res.headers && res.headers.get && res.headers.get('X-CC-Epoch'))
  if (res.status === 403 && res.clone) res.clone().json().then(b => {
    noteRefusal(403, b)
    // A level the server refused (a remembered choice gone stale, a revoked delegation): the page's switcher falls back to one the person holds.
    if (b && b.error === 'view_as_expired' && scope.viewAs) endViewAsLocally()  // the 30 minutes are up (or it was ended elsewhere)
    if (b && b.error === 'level_not_allowed' && scope.level && typeof window !== 'undefined') window.dispatchEvent(new Event('cc-level-refused'))
  }, () => {})
  // Not allowed (or signed out): nothing remembered from before may be shown again.
  if (res.status === 401 || res.status === 403) swrStore.clear()
  // A 401 on a call we signed (a token that expired mid-session) means signed out: end the session, show the login.
  if (res.status === 401 && (token || apiKey || signedIn) && !keepSession) {
    clearAuth()
    if (typeof window !== 'undefined') window.dispatchEvent(new Event('cc-signed-out'))
  }
  return res
}

export function createEventSource() {
  return new EventSource('/api/events')
}
