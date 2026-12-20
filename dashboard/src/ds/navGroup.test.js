import test from 'node:test'
import assert from 'node:assert/strict'
import { holdsPage, nextGroupOpen } from './navGroup.js'

const items = [{ to: '/w/a/context-catalog' }, { to: '/w/a/tools' }]

test('a page belongs to the group when it is one of its items or below one', () => {
  assert.equal(holdsPage(items, '/w/a/context-catalog'), true)
  assert.equal(holdsPage(items, '/w/a/context-catalog/node-1'), true)
  assert.equal(holdsPage(items, '/w/a/runs'), false)
  assert.equal(holdsPage(items, '/w/a/toolsx'), false)
  assert.equal(holdsPage([], '/x'), false)
})

test('auto-open only on navigation INTO the group; a collapse on one of its pages sticks, and the toggle is never dead', () => {
  assert.equal(nextGroupOpen({ open: false, wasIn: false, isIn: true }), true) // navigated into it
  assert.equal(nextGroupOpen({ open: false, wasIn: true, isIn: true }), false) // the user collapsed it while on one of its pages: stays collapsed
  assert.equal(nextGroupOpen({ open: true, wasIn: true, isIn: false }), true) // leaving does not close what the user opened
  assert.equal(nextGroupOpen({ open: false, wasIn: false, isIn: false }), false)
  // collapse, move between two of its pages (still inside), come back from outside: opens again only on the way in
  let open = true
  open = false // user collapses
  open = nextGroupOpen({ open, wasIn: true, isIn: true })
  assert.equal(open, false)
  open = nextGroupOpen({ open, wasIn: true, isIn: false })
  open = nextGroupOpen({ open, wasIn: false, isIn: true })
  assert.equal(open, true)
})

import { readGroupState, writeGroupState, initialGroupOpen, headerFocusTarget, GROUPS_KEY } from './navGroup.js'

test('remembered group state: guarded storage; only the holder opens by default; the viewer choice returns', () => {
  const store = new Map()
  globalThis.localStorage = { getItem: k => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)) }
  assert.deepEqual(readGroupState(), {})
  writeGroupState('Platform', true)
  writeGroupState('Operations', false)
  assert.deepEqual(readGroupState(), { Platform: true, Operations: false })
  store.set(GROUPS_KEY, 'not json'); assert.deepEqual(readGroupState(), {})
  store.set(GROUPS_KEY, '[1]'); assert.deepEqual(readGroupState(), {})
  assert.equal(initialGroupOpen({ isIn: true, saved: false }), true)
  assert.equal(initialGroupOpen({ isIn: false, saved: true }), true)
  assert.equal(initialGroupOpen({ isIn: false, saved: undefined }), false)
  globalThis.localStorage = { getItem() { throw new Error('blocked') }, setItem() { throw new Error('blocked') } }
  assert.deepEqual(readGroupState(), {}); writeGroupState('x', true)
  delete globalThis.localStorage
  assert.deepEqual(readGroupState(), {})
})

test('header arrow keys: Up/Down step, Home/End jump, others ignored', () => {
  assert.equal(headerFocusTarget('ArrowDown', 0, 5), 1)
  assert.equal(headerFocusTarget('ArrowDown', 4, 5), 4)
  assert.equal(headerFocusTarget('ArrowUp', 0, 5), 0)
  assert.equal(headerFocusTarget('ArrowUp', 3, 5), 2)
  assert.equal(headerFocusTarget('Home', 3, 5), 0)
  assert.equal(headerFocusTarget('End', 1, 5), 4)
  assert.equal(headerFocusTarget('Enter', 1, 5), -1)
})
