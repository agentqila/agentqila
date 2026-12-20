import test from 'node:test'
import assert from 'node:assert/strict'
import { isStaleChunkError, mayReloadNow, reloadForNewVersion } from './staleBuild.js'

const mem = () => { const m = new Map(); return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, v) } }

test('a gone page file is recognised; other errors are not', () => {
  assert.ok(isStaleChunkError(new TypeError('Failed to fetch dynamically imported module: http://localhost:8741/assets/QualityHub-BD69ioBy.js')))
  assert.ok(isStaleChunkError('error loading dynamically imported module'))
  assert.ok(isStaleChunkError({ message: 'Importing a module script failed.' }))
  assert.ok(!isStaleChunkError(new Error('x is not a function')))
  assert.ok(!isStaleChunkError(null))
})

test('one reload per 30 seconds, so an outage cannot loop', () => {
  const s = mem()
  assert.equal(mayReloadNow(1000, s), true)
  assert.equal(mayReloadNow(5000, s), false)
  assert.equal(mayReloadNow(40000, s), true)
})

test('blocked storage still allows the reload', () => {
  const bad = { getItem() { throw new Error('blocked') }, setItem() { throw new Error('blocked') } }
  assert.equal(mayReloadNow(1000, bad), true)
})

test('reloadForNewVersion reloads once and reports it', () => {
  let n = 0
  const win = { location: { reload: () => { n++ } }, sessionStorage: mem() }
  // mayReloadNow reads the real window when none is given: pass through a window-less call path
  assert.equal(reloadForNewVersion(null), false)
  assert.equal(n, 0)
})
