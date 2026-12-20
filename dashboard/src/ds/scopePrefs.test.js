import test from 'node:test'
import assert from 'node:assert/strict'
import { cleanScopePrefs, createScopePrefs, emptyScopePrefs, SCOPE_PREFS_KEY } from './scopePrefs.js'

const mem = () => { const m = new Map(); return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), m } }
const timers = () => { const t = { fn: null, cleared: 0, ms: 0 }; t.set = (fn, ms) => { t.fn = fn; t.ms = ms; return 1 }; t.clear = () => { t.cleared += 1; t.fn = null }; return t }

test('the empty document is the contract shape', () => {
  assert.deepEqual(emptyScopePrefs(), { v: 1, stars: [], hidden: [], order: {}, page_order: {}, recent: [] })
})

test('cleanScopePrefs keeps a well-formed document and drops junk without throwing', () => {
  assert.deepEqual(cleanScopePrefs(null), emptyScopePrefs())
  assert.deepEqual(cleanScopePrefs({ v: 2, stars: ['a'] }), emptyScopePrefs())
  const d = cleanScopePrefs({ v: 1, stars: ['a', 'a', 1, '', 'b'], hidden: ['n:x'], order: { p: ['a', 'b'], bad: 'x' }, page_order: [], recent: ['r1', 'r2'] })
  assert.deepEqual(d, { v: 1, stars: ['a', 'b'], hidden: ['n:x'], order: { p: ['a', 'b'] }, page_order: {}, recent: ['r1', 'r2'] })
  assert.equal(cleanScopePrefs({ v: 1, stars: Array.from({ length: 20 }, (_, i) => `s${i}`) }).stars.length, 8)
})

test('cached() reads the localStorage cache; a broken cache is the empty document', () => {
  const s = mem()
  const p = createScopePrefs({ storage: s, transport: { get: async () => null, put: async () => null } })
  assert.deepEqual(p.cached(), emptyScopePrefs())
  s.setItem(SCOPE_PREFS_KEY, JSON.stringify({ v: 1, stars: ['x'], hidden: [], order: {}, page_order: {}, recent: [] }))
  assert.deepEqual(p.cached().stars, ['x'])
  s.setItem(SCOPE_PREFS_KEY, '{not json')
  assert.deepEqual(p.cached(), emptyScopePrefs())
})

test('load() returns the account document and caches it', async () => {
  const s = mem()
  const p = createScopePrefs({ storage: s, transport: { get: async () => ({ v: 1, stars: ['w1'], hidden: [], order: {}, page_order: {}, recent: [] }), put: async () => null } })
  assert.deepEqual((await p.load()).stars, ['w1'])
  assert.deepEqual(JSON.parse(s.m.get(SCOPE_PREFS_KEY)).stars, ['w1'])
})

test('a 404 or a network error degrades quietly to the cache: no throw, no further calls', async () => {
  const s = mem()
  s.setItem(SCOPE_PREFS_KEY, JSON.stringify({ v: 1, stars: ['c'], hidden: [], order: {}, page_order: {}, recent: [] }))
  let calls = 0
  const p = createScopePrefs({ storage: s, transport: { get: async () => { calls += 1; return null }, put: async () => { calls += 1; return null } } })
  assert.deepEqual((await p.load()).stars, ['c'])
  assert.equal(p.unavailable, true)
  await p.load()
  p.save({ ...emptyScopePrefs(), stars: ['d'] })
  await p.flush()
  assert.equal(calls, 1)
  assert.deepEqual(JSON.parse(s.m.get(SCOPE_PREFS_KEY)).stars, ['d'])   // the cache still takes the choice
})

test('save() writes the cache at once and the account once, 400 ms after the last change', async () => {
  const s = mem(); const t = timers(); const puts = []
  const p = createScopePrefs({ storage: s, transport: { get: async () => null, put: async d => { puts.push(d); return d } }, setTimer: t.set, clearTimer: t.clear })
  p.save({ ...emptyScopePrefs(), stars: ['a'] })
  p.save({ ...emptyScopePrefs(), stars: ['a', 'b'] })
  assert.equal(t.ms, 400)
  assert.equal(t.cleared, 1)
  assert.deepEqual(JSON.parse(s.m.get(SCOPE_PREFS_KEY)).stars, ['a', 'b'])
  assert.equal(puts.length, 0)
  t.fn(); await new Promise(r => setImmediate(r))
  assert.equal(puts.length, 1)
  assert.deepEqual(puts[0].stars, ['a', 'b'])
})

test('a blocked storage does not throw', async () => {
  const p = createScopePrefs({ storage: { getItem() { throw new Error('x') }, setItem() { throw new Error('x') } }, transport: { get: async () => null, put: async () => null } })
  assert.deepEqual(p.cached(), emptyScopePrefs())
  p.save(emptyScopePrefs())
  assert.deepEqual(await p.load(), emptyScopePrefs())
})
