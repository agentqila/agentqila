import test from 'node:test'
import assert from 'node:assert/strict'
import { emptyScopePrefs } from './scopePrefs.js'
import { byOrder, canDrop, dropAfter, moveIn, nodeKey, pageKey, groupKey, pushRecent, recentChips, reorder, setHidden, toggleStar, unhideAll } from './scopePrefsOps.js'

test('stars: add, remove, and a ninth is refused with a sentence', () => {
  let d = emptyScopePrefs()
  for (let i = 0; i < 8; i++) d = toggleStar(d, `w${i}`).doc
  const r = toggleStar(d, 'w9')
  assert.equal(r.doc, d)
  assert.match(r.message, /up to 8/)
  const off = toggleStar(d, 'w3')
  assert.equal(off.doc.stars.length, 7)
  assert.equal(off.message, '')
})

test('recent: newest first, no org, capped; chips exclude stars and show 4', () => {
  let d = emptyScopePrefs()
  for (const id of ['a', 'b', 'c', 'd', 'e', 'f', 'org']) d = pushRecent(d, id, 'org')
  assert.deepEqual(d.recent, ['f', 'e', 'd', 'c', 'b'])
  assert.equal(pushRecent(d, 'f', 'org'), d)
  const s = { ...d, stars: ['e'] }
  assert.deepEqual(recentChips(s, 'org'), ['f', 'd', 'c', 'b'])
})

test('hidden keys toggle and unhide all', () => {
  let d = setHidden(emptyScopePrefs(), nodeKey('x'), true)
  d = setHidden(d, pageKey('ws', 'runs'), true)
  d = setHidden(d, groupKey('ws', 'govern'), true)
  assert.deepEqual(d.hidden, ['n:x', 'p:ws|runs', 'g:ws|govern'])
  assert.equal(setHidden(d, 'n:x', true), d)
  assert.deepEqual(unhideAll(d).hidden, [])
})

test('reorder and moveIn work within one list', () => {
  assert.deepEqual(reorder(['a', 'b', 'c'], 'c', 'a', false), ['c', 'a', 'b'])
  assert.deepEqual(reorder(['a', 'b', 'c'], 'a', 'b', true), ['b', 'a', 'c'])
  assert.deepEqual(moveIn(['a', 'b', 'c'], 'c', 'top'), ['c', 'a', 'b'])
  assert.deepEqual(moveIn(['a', 'b', 'c'], 'a', 1), ['b', 'a', 'c'])
  const same = ['a', 'b']
  assert.equal(moveIn(same, 'a', -1), same)
  assert.equal(moveIn(same, 'b', 1), same)
})

test('byOrder puts the listed ones first and keeps the rest in place', () => {
  assert.deepEqual(byOrder(['a', 'b', 'c', 'd'], ['c', 'a']), ['c', 'a', 'b', 'd'])
  assert.deepEqual(byOrder(['a', 'b'], undefined), ['a', 'b'])
})

test('drops are allowed only for the same kind inside the same parent', () => {
  const a = { type: 'node', parent: 'eng', id: 'x' }
  assert.equal(canDrop(a, { type: 'node', parent: 'eng', id: 'y' }), true)
  assert.equal(canDrop(a, { type: 'node', parent: 'fin', id: 'y' }), false)
  assert.equal(canDrop(a, { type: 'page', parent: 'eng', id: 'y' }), false)
  assert.equal(canDrop(a, a), false)
  assert.equal(dropAfter(60, { top: 0, height: 100 }), true)
  assert.equal(dropAfter(40, { top: 0, height: 100 }), false)
})
