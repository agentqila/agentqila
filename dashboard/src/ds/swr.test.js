import test from 'node:test'
import assert from 'node:assert/strict'
import { ageText, createSwrStore, oldestAt, swrKey, swrNote, SWR_MAX_AGE_MS } from './swr.js'

const clock = (t = 1000) => { const c = { t, now: () => c.t }; return c }

test('key carries workspace, scope and the full read URL', () => {
  const a = swrKey('/api/reliability?range=7d&runs=a', { workspace: 'ws_a', scope: 'org_x' })
  assert.equal(a, 'ws_a|org_x|/api/reliability?range=7d&runs=a')
  assert.notEqual(a, swrKey('/api/reliability?range=7d&runs=a', { workspace: 'ws_b', scope: 'org_x' }))
  assert.notEqual(a, swrKey('/api/reliability?range=7d&runs=a', { workspace: 'ws_a', scope: 'ns_y' }))
  assert.notEqual(a, swrKey('/api/reliability?range=7d&runs=b', { workspace: 'ws_a', scope: 'org_x' }))
  assert.equal(swrKey('u', {}), '-|org_default|u')  // local mode: no workspace
})

test('marker text', () => {
  assert.equal(ageText(1000), 'updated just now')
  assert.equal(ageText(40000), 'updated 40 s ago')
  assert.equal(ageText(3 * 60000 + 5000), 'updated 3 min ago')
  assert.equal(ageText(2 * 3600000 + 1), 'updated 2 h ago')
  assert.equal(ageText(-1), '')
  assert.equal(ageText(undefined), '')
})

test('a stale or failed refresh is always marked, a fresh one is not', () => {
  assert.equal(swrNote({ at: undefined, now: 5 }), null)
  const fresh = swrNote({ at: 0, now: 40000 })
  assert.deepEqual([fresh.kind, fresh.stale, fresh.text], ['fresh', false, 'updated 40 s ago'])
  const re = swrNote({ at: 0, now: 40000, revalidating: true })
  assert.equal(re.stale, true)
  assert.match(re.text, /updated 40 s ago\. Refreshing\./)
  const failed = swrNote({ at: 0, now: 40000, revalidating: false, refreshError: 'HTTP 500' })
  assert.equal(failed.kind, 'failed')
  assert.equal(failed.stale, true)
  assert.match(failed.text, /Refresh failed \(HTTP 500\); showing earlier data\./)
  assert.match(failed.text, /updated 40 s ago/)
  assert.doesNotMatch(failed.text, /something went wrong/i)
})

test('oldest time of several reads', () => {
  assert.equal(oldestAt([{ updatedAt: 5 }, { updatedAt: 3 }, null, {}]), 3)
  assert.equal(oldestAt([]), undefined)
  assert.equal(oldestAt(undefined), undefined)
})

test('store keeps the last good answer and drops it when too old', () => {
  const c = clock()
  const s = createSwrStore({ now: c.now })
  assert.equal(s.get('k'), null)
  s.set('k', { a: 1 })
  assert.deepEqual(s.get('k'), { data: { a: 1 }, at: 1000 })
  c.t += SWR_MAX_AGE_MS + 1
  assert.equal(s.get('k'), null)
  assert.equal(s.size, 0)
})

test('clear drops everything (workspace change, scope change, sign-out, 401/403)', () => {
  const s = createSwrStore()
  s.set('a', 1); s.set('b', 2)
  assert.equal(s.size, 2)
  s.clear()
  assert.equal(s.size, 0)
  assert.equal(s.get('a'), null)
})

test('an answer that arrives after a clear is not stored', async () => {
  const s = createSwrStore()
  const gen = s.generation
  s.clear()
  assert.equal(s.set('a', 1, gen), null)
  assert.equal(s.get('a'), null)
  assert.ok(s.set('a', 1, s.generation))
})

test('identical in-flight reads share one request; a different key does not; clear forgets the flight', async () => {
  const s = createSwrStore()
  let calls = 0
  let release
  const run = () => { calls += 1; return new Promise(r => { release = r }) }
  const p1 = s.dedupe('k', run)
  const p2 = s.dedupe('k', run)
  assert.equal(p1, p2)
  await Promise.resolve()
  assert.equal(calls, 1)
  s.dedupe('other', () => Promise.resolve(1))
  await Promise.resolve()
  assert.equal(calls, 1)
  s.clear()
  s.dedupe('k', () => Promise.resolve('new'))  // the flight of the old generation is not joined
  await Promise.resolve()
  release('x')
  assert.equal(await p1, 'x')
})

test('after settling, a new call starts a new request', async () => {
  const s = createSwrStore()
  let calls = 0
  await s.dedupe('k', async () => { calls += 1 })
  await s.dedupe('k', async () => { calls += 1 })
  assert.equal(calls, 2)
})

test('a failed read is not remembered as an answer and the next call retries', async () => {
  const s = createSwrStore()
  await assert.rejects(s.dedupe('k', async () => { throw new Error('boom') }))
  assert.equal(s.get('k'), null)
  assert.equal(await s.dedupe('k', async () => 7), 7)
})
