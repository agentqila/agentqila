import test from 'node:test'
import assert from 'node:assert/strict'
import { sharedJson, clearSharedReads, pendingSharedReads, hourAlignedSince, contextKey } from './sharedRead.js'

// Only IN-FLIGHT reads are shared (a hub headline and the tab body below it asking at the same moment). Nothing resolved is kept:
// scope, workspace and the signed-in user travel as headers, so a kept answer could be another principal's.

const deferred = () => { let resolve, reject; const p = new Promise((a, b) => { resolve = a; reject = b }); return { p, resolve, reject } }

test('two readers at the same moment share one request, and the entry is gone once it settles', async () => {
  clearSharedReads()
  let n = 0
  const d = deferred()
  const fetcher = () => { n += 1; return d.p }
  const a = sharedJson('/x', fetcher, 'ctx')
  const b = sharedJson('/x', fetcher, 'ctx')
  assert.equal(n, 1); assert.equal(pendingSharedReads(), 1)
  d.resolve({ v: 1 })
  assert.deepEqual(await a, { v: 1 }); assert.deepEqual(await b, { v: 1 })
  await Promise.resolve()
  assert.equal(pendingSharedReads(), 0)
  await sharedJson('/x', fetcher, 'ctx') // a later ask is a new request: no resolved result is kept
  assert.equal(n, 2)
})

test('a failed read is forgotten too, and the next ask tries again', async () => {
  clearSharedReads()
  let n = 0
  const d = deferred()
  const first = sharedJson('/z', () => { n += 1; return d.p }, 'ctx')
  d.reject(new Error('boom'))
  await assert.rejects(first)
  await Promise.resolve()
  assert.equal(pendingSharedReads(), 0)
  assert.equal(await sharedJson('/z', async () => { n += 1; return 7 }, 'ctx'), 7)
  assert.equal(n, 2)
})

test('two principals, scopes or workspaces asking for the same url at the same moment never share a response', async () => {
  clearSharedReads()
  const da = deferred(), db = deferred()
  const a = sharedJson('/api/overview', () => da.p, contextKey({ epoch: 1, workspace: 'ws_a', scope: 'org', token: 'tok-alice' }))
  const b = sharedJson('/api/overview', () => db.p, contextKey({ epoch: 1, workspace: 'ws_a', scope: 'org', token: 'tok-bob' }))
  const c = sharedJson('/api/overview', () => db.p, contextKey({ epoch: 1, workspace: 'ws_b', scope: 'org', token: 'tok-alice' }))
  const d = sharedJson('/api/overview', () => db.p, contextKey({ epoch: 2, workspace: 'ws_a', scope: 'cat_f', token: 'tok-alice' }))
  assert.equal(pendingSharedReads(), 4)
  da.resolve('alice'); db.resolve('other')
  assert.equal(await a, 'alice'); assert.equal(await b, 'other'); assert.equal(await c, 'other'); assert.equal(await d, 'other')
})

test('the context key hides the token (a hash, never the token) and differs per epoch, workspace, scope and identity', () => {
  const base = { epoch: 1, workspace: 'w', scope: 's', token: 'secret-token' }
  const k = contextKey(base)
  assert.ok(!k.includes('secret-token'))
  for (const change of [{ epoch: 2 }, { workspace: 'x' }, { scope: 't' }, { token: 'other' }]) assert.notEqual(contextKey({ ...base, ...change }), k)
  assert.equal(contextKey({ ...base }), k)
})

test('clearSharedReads (scope or workspace change, sign-out, sign-in) drops every pending entry', () => {
  clearSharedReads()
  sharedJson('/a', () => new Promise(() => {}), 'ctx')
  sharedJson('/b', () => new Promise(() => {}), 'ctx')
  assert.equal(pendingSharedReads(), 2)
  clearSharedReads()
  assert.equal(pendingSharedReads(), 0)
})

test('hour-aligned since gives the same string for two readers in one hour', () => {
  const t = Date.parse('2026-11-08T10:17:30Z')
  assert.equal(hourAlignedSince(720, t), hourAlignedSince(720, t + 1000))
  assert.equal(hourAlignedSince(1, t), '2026-11-08T09:00:00.000Z')
})
