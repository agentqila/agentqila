// The selected scope (an organization, catalog or namespace id) and the hygiene of changing it:
// - every API call carries the scope in the X-CC-Scope header;
// - changing the scope aborts every request still in flight and bumps an epoch;
// - a response that arrives for an older epoch is discarded (StaleScopeError), never shown under the new scope;
// - listeners (the live stream, the routed page) reconnect or remount on the new epoch.
// The choice is remembered per browser (localStorage, best effort: private windows and blocked storage fall back to
// the organization). Pure apart from the storage and AbortController it is given.
// Shared mode adds the workspace (spec 7.1): taken from the URL, sent as X-CC-Workspace when set (never in local mode,
// where nothing sets it), remembered as cc_workspace; switching it uses the same hygiene and resets the scope.

export const SCOPE_KEY = 'cc_scope'
export const SCOPE_HEADER = 'X-CC-Scope'
export const ORG_DEFAULT = 'org_default'
const SCOPE_ID = /^(org|cat|ns)_[a-z0-9_]{1,44}$/
export const WORKSPACE_KEY = 'cc_workspace'
export const WORKSPACE_HEADER = 'X-CC-Workspace'
const WORKSPACE_ID = /^ws_[a-z0-9_]{1,44}$/
// View levels (spec 2026-11-23): the level a data page is looked at from, sent as X-CC-Level (+ X-CC-Department) to the
// routes that honour it (the server lists them in /api/me/view-scopes); never to any other route, never when none is chosen.
export const LEVEL_HEADER = 'X-CC-Level'
export const DEPARTMENT_HEADER = 'X-CC-Department'
// View as (spec 2026-11-23, section 9): an org admin's read-only preview of a lower role. The session id goes out on EVERY
// request while it runs (the server validates it against the signed-in person and refuses every write).
export const VIEW_AS_HEADER = 'X-CC-View-As'
const VIEW_AS_ID = /^va_[A-Za-z0-9_-]{8,64}$/
export const VIEW_LEVELS = ['org', 'department', 'workspace', 'user']
const DEPARTMENT_ID = /^[A-Za-z0-9_-]{1,64}$/

export function validLevel(level, department = '') {
  return level === '' || (VIEW_LEVELS.includes(level) && (department === '' || DEPARTMENT_ID.test(department)))
}

// Whether `url` (path, optionally with a query) is one of the routes that honour the level header.
export function isLeveledPath(url, routes) {
  if (typeof url !== 'string' || !Array.isArray(routes) || routes.length === 0) return false
  const path = url.split('?')[0]
  return routes.includes(path)
}

export class StaleScopeError extends Error {
  constructor() {
    super('scope changed while this request was in flight')
    this.name = 'StaleScopeError'
  }
}

// True for a request ended by a scope change: aborted in flight (AbortError) or answered for an older epoch
// (StaleScopeError). Such a request is not a failure: the page shows nothing for it and keeps no state from it.
export function isScopeChange(e) {
  return !!e && typeof e === 'object' && (e instanceof StaleScopeError || e.name === 'AbortError' || e.name === 'StaleScopeError')
}

// A catch handler that reports every failure except a scope change, which it swallows.
export function unlessScopeChanged(onError) {
  return e => { if (!isScopeChange(e)) onError(e) }
}

export function validScope(id) {
  return typeof id === 'string' && SCOPE_ID.test(id)
}

export function loadScope(storage) {
  try {
    const v = (storage || globalThis.localStorage).getItem(SCOPE_KEY)
    return validScope(v) ? v : ORG_DEFAULT
  } catch {
    return ORG_DEFAULT
  }
}

export function saveScope(id, storage) {
  try { (storage || globalThis.localStorage).setItem(SCOPE_KEY, id) } catch { /* no storage: the choice lasts for the page */ }
}

// Sign-out or a different user: the next sign-in starts at the organization, never at the last user's department.
export function forgetScope(storage) {
  try { (storage || globalThis.localStorage).removeItem(SCOPE_KEY) } catch { /* no storage: nothing remembered */ }
}

export function validWorkspace(id) {
  return typeof id === 'string' && WORKSPACE_ID.test(id)
}

// The remembered workspace, or null (none, invalid, or no storage).
export function loadWorkspace(storage) {
  try {
    const v = (storage || globalThis.localStorage).getItem(WORKSPACE_KEY)
    return validWorkspace(v) ? v : null
  } catch {
    return null
  }
}

export function saveWorkspace(id, storage) {
  try { (storage || globalThis.localStorage).setItem(WORKSPACE_KEY, id) } catch { /* no storage: nothing remembered */ }
}

export function forgetWorkspace(storage) {
  try { (storage || globalThis.localStorage).removeItem(WORKSPACE_KEY) } catch { /* no storage: nothing remembered */ }
}

// The scope to use once the user's tree is known: the remembered one if the tree holds it, else the organization.
// An empty tree (not read yet, or failed) keeps the choice.
export function scopeInTree(id, nodes) {
  if (!Array.isArray(nodes) || nodes.length === 0) return id
  return nodes.some(n => n && n.id === id) ? id : ORG_DEFAULT
}

export function createScopeController(initial = ORG_DEFAULT) {
  let scope = validScope(initial) ? initial : ORG_DEFAULT
  let workspace = null
  let level = ''
  let department = ''
  let routes = []
  let gate = null
  let viewAs = ''
  let epoch = 0
  const inflight = new Set()
  const listeners = new Set()
  const abortAll = () => {
    for (const ac of inflight) ac.abort()
    inflight.clear()
  }
  return {
    get scope() { return scope },
    get workspace() { return workspace },
    get level() { return level },
    get department() { return department },
    get viewAs() { return viewAs },
    get epoch() { return epoch },
    get inflight() { return inflight.size },
    // A request starts: its AbortController (aborted on a scope change) and the epoch it belongs to.
    begin() {
      const ac = new AbortController()
      inflight.add(ac)
      return { signal: ac.signal, epoch, scope, workspace, level, department, routes, gate, viewAs, done: () => inflight.delete(ac) }
    },
    isCurrent(e) { return e === epoch },
    change(next) {
      if (!validScope(next) || next === scope) return false
      abortAll()
      scope = next
      epoch += 1
      for (const fn of listeners) fn(scope, epoch, workspace)
      return true
    },
    // Another workspace (or null: none, as in local mode and after sign-out): abort, new epoch, scope back to the
    // organization (the server reads it within the workspace).
    // The level a page is looked at from ('' = none: the workspace as before, no header). Like a scope change it aborts
    // what is in flight and bumps the epoch, so nothing answered for the old level is shown under the new one.
    changeLevel(next, dept = '') {
      if (!validLevel(next, dept)) return false
      const d = next === 'department' ? dept : ''
      if (next === level && d === department) return false
      abortAll()
      level = next
      department = d
      epoch += 1
      for (const fn of listeners) fn(scope, epoch, workspace)
      return true
    },
    // Start ('va_...') or end ('') a view-as preview. Like a scope change it aborts what is in flight and bumps the epoch, so
    // nothing answered as the admin is shown under the preview (or the reverse). The level chosen before is dropped.
    changeViewAs(next) {
      const id = next && VIEW_AS_ID.test(next) ? next : ''
      if (id === viewAs) return false
      abortAll()
      viewAs = id
      level = ''
      department = ''
      epoch += 1
      for (const fn of listeners) fn(scope, epoch, workspace)
      return true
    },
    // The routes that honour the level header (from the server); no epoch change: nothing is refetched for a list.
    // A predicate: the level header goes out only while it returns true (the person is on the page that chose the level).
    setLevelGate(fn) { gate = typeof fn === 'function' ? fn : null },
    setLeveledRoutes(list) { routes = Array.isArray(list) ? list.filter(r => typeof r === 'string') : [] },
    changeWorkspace(next) {
      if ((next !== null && !validWorkspace(next)) || next === workspace) return false
      abortAll()
      workspace = next
      level = ''
      department = ''
      scope = ORG_DEFAULT
      epoch += 1
      for (const fn of listeners) fn(scope, epoch, workspace)
      return true
    },
    subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn) },
  }
}

// A request that has not answered after this long is stopped and shown as an error (never a spinner for ever).
export const REQUEST_TIMEOUT_MS = 30000

export class RequestTimeoutError extends Error {
  constructor(ms) {
    super(`No answer after ${Math.round(ms / 1000)} seconds; the request was stopped. Try again.`)
    this.name = 'RequestTimeoutError'
    this.timedOut = true
  }
}

export function isRequestTimeout(e) {
  return !!e && (e.name === 'RequestTimeoutError' || e.timedOut === true)
}

// One signal that aborts when any of `signals` aborts or after `ms` (0 = no timeout). `timedOut()` tells which.
export function withTimeout(signals, ms, { setTimer = setTimeout, clearTimer = clearTimeout } = {}) {
  const ac = new AbortController()
  let timed = false
  const live = signals.filter(Boolean)
  const onAbort = () => ac.abort()
  for (const s of live) {
    if (s.aborted) ac.abort()
    else s.addEventListener('abort', onAbort, { once: true })
  }
  const timer = ms > 0 ? setTimer(() => { timed = true; ac.abort() }, ms) : null
  return {
    signal: ac.signal,
    timedOut: () => timed,
    clear: () => {
      if (timer !== null) clearTimer(timer)
      for (const s of live) s.removeEventListener('abort', onAbort)
    },
  }
}

// fetch with the scope header (and the workspace header when a workspace is set), the controller's abort signal
// (unless the caller passes its own), the stale check and the request timeout (options.timeoutMs; 0 turns it off).
export async function scopedFetch(ctrl, fetchImpl, url, options = {}) {
  const t = ctrl.begin()
  const { timeoutMs = REQUEST_TIMEOUT_MS, ...rest } = options
  const headers = { ...(rest.headers || {}), [SCOPE_HEADER]: t.scope }
  if (t.workspace) headers[WORKSPACE_HEADER] = t.workspace
  if (t.viewAs) headers[VIEW_AS_HEADER] = t.viewAs
  if (t.level && isLeveledPath(url, t.routes) && (!t.gate || t.gate())) {
    headers[LEVEL_HEADER] = t.level
    if (t.department) headers[DEPARTMENT_HEADER] = t.department
  }
  const guard = withTimeout([rest.signal || t.signal], timeoutMs)
  try {
    const res = await fetchImpl(url, { ...rest, headers, signal: guard.signal })
    if (!ctrl.isCurrent(t.epoch)) throw new StaleScopeError()
    return res
  } catch (e) {
    if (guard.timedOut() && ctrl.isCurrent(t.epoch)) throw new RequestTimeoutError(timeoutMs)
    throw e
  } finally {
    guard.clear()
    t.done()
  }
}

// "Organization / Finance / Payroll" for an id, from the tree nodes ([{id, name, parent}]); the id when unknown.
export function scopeLabel(id, nodes) {
  return scopeLabeler(nodes)(id)
}

// scopeLabel over one node list for many ids: the id index is built once (a selector labels every node of a
// 1,000-node tree; rebuilding it per id was quadratic).
export function scopeLabeler(nodes) {
  const byId = new Map((nodes || []).map(n => [n.id, n]))
  return id => {
    const names = []
    let cur = byId.get(id)
    let guard = 0
    while (cur && guard++ < 4) {
      names.unshift(cur.name)
      cur = cur.parent ? byId.get(cur.parent) : null
    }
    return names.length ? names.join(' / ') : id
  }
}
