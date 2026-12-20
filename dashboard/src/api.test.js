import test from 'node:test'
import assert from 'node:assert/strict'

// api.js reads localStorage and fetch from the page; give it in-memory stand-ins before it loads.
const store = new Map()
globalThis.localStorage = {
  getItem: k => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: k => store.delete(k),
}
const calls = []
globalThis.fetch = (url, opts = {}) => { calls.push({ url, headers: { ...(opts.headers || {}) } }); return Promise.resolve({ status: 200 }) }
store.set('cc_scope', 'cat_f')
const api = await import('./api.js')

test('with no workspace set, a request carries the same headers as before (local mode)', async () => {
  assert.equal(api.currentWorkspace(), null)
  await api.apiFetch('/api/runs')
  assert.deepEqual(calls.at(-1).headers, { 'X-CC-Scope': 'cat_f' })
})

test('setWorkspace sends X-CC-Workspace, remembers it, and keeps the remembered scope on first entry only', async () => {
  api.setWorkspace('ws_fin')
  assert.equal(api.currentWorkspace(), 'ws_fin')
  assert.equal(store.get('cc_workspace'), 'ws_fin')
  assert.equal(api.rememberedWorkspace(), 'ws_fin')
  await api.apiFetch('/api/runs')
  assert.deepEqual(calls.at(-1).headers, { 'X-CC-Scope': 'cat_f', 'X-CC-Workspace': 'ws_fin' })
  api.setWorkspace('ws_ops')
  await api.apiFetch('/api/runs')
  assert.deepEqual(calls.at(-1).headers, { 'X-CC-Scope': 'org_default', 'X-CC-Workspace': 'ws_ops' })
  assert.equal(store.get('cc_scope'), 'org_default')
  api.setWorkspace('bogus')
  assert.equal(api.currentWorkspace(), 'ws_ops', 'an invalid id changes nothing')
})

test('sign-out forgets the workspace and stops sending it', async () => {
  api.clearAuth()
  assert.equal(api.currentWorkspace(), null)
  assert.equal(store.has('cc_workspace'), false)
  await api.apiFetch('/api/runs')
  assert.deepEqual(calls.at(-1).headers, { 'X-CC-Scope': 'org_default' })
})

test('a 401 signs the session out, unless the call keeps the session (local handling of a denied feature)', async () => {
  const realFetch = globalThis.fetch
  globalThis.fetch = () => Promise.resolve({ status: 401 })
  store.set('cc_auth_token', 'tok')
  await api.apiFetch('/v1/debug/paused', { keepSession: true })
  assert.equal(store.get('cc_auth_token'), 'tok', 'kept')
  await api.apiFetch('/api/runs')
  assert.equal(store.has('cc_auth_token'), false, 'cleared by an ordinary call')
  globalThis.fetch = realFetch
})

import { sharedJson, pendingSharedReads, clearSharedReads } from './ds/sharedRead.js'

test('the shared-read key follows workspace, scope epoch and identity; a scope or workspace change, sign-in and sign-out drop pending shared reads', () => {
  const never = () => new Promise(() => {})
  localStorage.removeItem('cc_auth_token')
  const k0 = api.readContextKey()
  api.setAuthToken('tok-one')
  const k1 = api.readContextKey()
  assert.notEqual(k0, k1)
  assert.ok(!k1.includes('tok-one'))
  clearSharedReads()
  sharedJson('/api/overview', never, k1)
  assert.equal(pendingSharedReads(), 1)
  api.setAuthToken('tok-two') // another user signs in: nothing pending survives, and the key differs
  assert.equal(pendingSharedReads(), 0)
  assert.notEqual(api.readContextKey(), k1)
  sharedJson('/api/overview', never, api.readContextKey())
  api.setWorkspace('ws_other')
  assert.equal(pendingSharedReads(), 0)
  sharedJson('/api/overview', never, api.readContextKey())
  api.setScope('cat_other')
  assert.equal(pendingSharedReads(), 0)
  sharedJson('/api/overview', never, api.readContextKey())
  api.clearAuth()
  assert.equal(pendingSharedReads(), 0)
})

test('a different api key drops remembered answers and in-flight shared reads, like a sign-in', async () => {
  const { swrStore } = await import('./ds/swr.js')
  const never = () => new Promise(() => {})
  clearSharedReads()
  sharedJson('/api/overview', never, api.readContextKey())
  assert.equal(pendingSharedReads(), 1)
  swrStore.set('remembered', { answer: 1 })
  assert.ok(swrStore.get('remembered'))
  api.setApiKey('key-two')
  assert.equal(pendingSharedReads(), 0)
  assert.equal(swrStore.get('remembered'), null)
})

test('the sign-in token is never written to disk; a change with no bearer says it is by cookie; the legacy copy is dropped', async () => {
  api.clearAuth()
  store.set('cc_auth_token', 'old-disk-copy')
  api.markSignedIn()
  assert.equal(store.has('cc_auth_token'), false, 'an older version\'s copy is removed once the cookie session is confirmed')
  api.setAuthToken('tok-memory')
  assert.equal(store.has('cc_auth_token'), false, 'not stored')
  assert.equal(api.getAuthToken(), 'tok-memory', 'held for this tab only')
  api.clearAuth()
  assert.equal(api.getAuthToken(), '')
  api.markSignedIn()  // the cookie session: no token the page can read
  await api.apiFetch('/api/profile', { method: 'PATCH', body: '{}' })
  assert.equal(calls.at(-1).headers['X-CC-CSRF'], '1')
  assert.equal(calls.at(-1).headers['Authorization'], undefined)
  await api.apiFetch('/api/profile')
  assert.equal(calls.at(-1).headers['X-CC-CSRF'], undefined, 'a read needs no header')
  api.clearAuth()
})
