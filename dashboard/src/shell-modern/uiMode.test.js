import test from 'node:test'
import assert from 'node:assert/strict'
import { resolveUiMode, normalizeMode, readStoredMode, writeStoredMode, UI_MODE_KEY, normalizeTheme } from './uiMode.js'

const fake = () => { const m = new Map(); return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k) } }

test('default: classic unless the server default (CC_MODERN_UI) says modern', () => {
  assert.equal(resolveUiMode({}), 'classic')
  assert.equal(resolveUiMode({ serverDefault: false }), 'classic')
  assert.equal(resolveUiMode({ serverDefault: undefined }), 'classic')   // an older server has no field
  assert.equal(resolveUiMode({ serverDefault: true }), 'modern')
  assert.equal(resolveUiMode({ serverDefault: 'on' }), 'classic')         // only the boolean the server sends counts
})

test('the remembered choice wins over the server default, both ways', () => {
  assert.equal(resolveUiMode({ stored: 'classic', serverDefault: true }), 'classic')
  assert.equal(resolveUiMode({ stored: 'modern', serverDefault: false }), 'modern')
  assert.equal(resolveUiMode({ stored: 'garbage', serverDefault: true }), 'modern')   // an invalid stored value is ignored
  assert.equal(resolveUiMode({ stored: '', serverDefault: false }), 'classic')
})

test('the choice is stored under one key and read back; only the two modes are accepted', () => {
  const s = fake()
  assert.equal(readStoredMode(s), null)
  assert.equal(writeStoredMode('modern', s), true)
  assert.equal(s.getItem(UI_MODE_KEY), 'modern')
  assert.equal(readStoredMode(s), 'modern')
  assert.equal(writeStoredMode('dark', s), false)
  assert.equal(s.getItem(UI_MODE_KEY), 'modern')
  assert.equal(normalizeMode('classic'), 'classic'); assert.equal(normalizeMode(null), null)
  assert.equal(normalizeTheme('light'), 'light'); assert.equal(normalizeTheme('x'), null)
})

test('blocked storage never throws; the choice still holds in memory', () => {
  const boom = { getItem() { throw new Error('blocked') }, setItem() { throw new Error('blocked') }, removeItem() { throw new Error('blocked') } }
  assert.doesNotThrow(() => writeStoredMode('classic', boom))
  assert.equal(readStoredMode(boom), 'classic')
})

import { modeUndecided, readCachedDefault, writeCachedDefault, DEFAULT_KEY } from './uiMode.js'
test('the frame waits when nothing says which mode, and not when the choice, the server or the last visit does', () => {
  assert.equal(modeUndecided({}), true)
  assert.equal(modeUndecided({ stored: 'classic' }), false)
  assert.equal(modeUndecided({ serverDefault: false }), false)
  assert.equal(modeUndecided({ cachedDefault: true }), false)
  assert.equal(modeUndecided({ stored: 'bogus' }), true)
})
test('the server default seen last visit is remembered and read back', () => {
  const m = new Map(); const store = { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, v) }
  assert.equal(readCachedDefault(store), undefined)
  writeCachedDefault(true, store); assert.equal(m.get(DEFAULT_KEY), 'modern'); assert.equal(readCachedDefault(store), true)
  writeCachedDefault(false, store); assert.equal(readCachedDefault(store), false)
  writeCachedDefault('x', store); assert.equal(readCachedDefault(store), false)
})
