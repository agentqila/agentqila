import test from 'node:test'
import assert from 'node:assert/strict'
import { excludedMap, navItemAllowed, navKeyForPath, pathExcludedId, excludedText } from './capability.js'

// What /api/capabilities/effective returns for a workspace where an admin narrowed Quality (the server's Rust scope_hidden).
const payload = { excluded: [], features_off: [{ id: 'quality_monitor', level: 'workspace', nav: ['quality'] }], nav_hidden: ['quality'] }

test('a nav key the scope switched off hides that page and its sub-pages, nothing else', () => {
  const map = excludedMap(payload)
  assert.equal(navItemAllowed({ to: '/quality' }, map), false)
  assert.equal(pathExcludedId('/quality/datasets', map) !== '', true)
  for (const to of ['/', '/runs', '/cost', '/guard', '/incidents', '/settings']) assert.equal(navItemAllowed({ to }, map), true, to)
})

test('the notice names an administrator and the level, not a policy file', () => {
  const map = excludedMap(payload)
  assert.equal(excludedText(map, 'nav:quality'), 'Switched off by an administrator (workspace level).')
})

test('fails open: no list, a bad list or a failed read hides nothing', () => {
  for (const bad of [null, {}, { nav_hidden: 'quality' }, { nav_hidden: [7, null] }]) {
    const map = excludedMap(bad)
    assert.equal(navItemAllowed({ to: '/quality' }, map), true)
  }
})

test('paths find their nav key on a boundary; the root page matches only itself', () => {
  assert.equal(navKeyForPath('/quality/results'), 'quality')
  assert.equal(navKeyForPath('/qualityx'), '')
  assert.equal(navKeyForPath('/'), 'overview')
  assert.equal(navKeyForPath('/runs/compare'), 'compare')
  assert.equal(navKeyForPath('/runs/abc'), 'runs')
})
