import test from 'node:test'
import assert from 'node:assert/strict'
import { nextTrapIndex, pickInitialFocus, inertTargets, isTop, pushDialog, popDialog, FOCUSABLE_SELECTOR } from './focusTrap.js'
import { prefersReducedMotion, chartAnimation, scrollBehavior } from './motion.js'

test('trap: Tab on the last element wraps to the first, Shift+Tab on the first wraps to the last', () => {
  assert.equal(nextTrapIndex(3, 2, false), 0)
  assert.equal(nextTrapIndex(3, 0, true), 2)
})

test('trap: inside the dialog the browser moves focus itself (null)', () => {
  assert.equal(nextTrapIndex(3, 0, false), null)
  assert.equal(nextTrapIndex(3, 1, false), null)
  assert.equal(nextTrapIndex(3, 1, true), null)
  assert.equal(nextTrapIndex(3, 2, true), null)
})

test('trap: focus outside the focusables (on the panel or the page) is pulled in at the matching end', () => {
  assert.equal(nextTrapIndex(3, -1, false), 0)
  assert.equal(nextTrapIndex(3, -1, true), 2)
  assert.equal(nextTrapIndex(3, 9, false), 0)
})

test('trap: a single focusable keeps focus on itself; none keeps it on the panel', () => {
  assert.equal(nextTrapIndex(1, 0, false), 0)
  assert.equal(nextTrapIndex(1, 0, true), 0)
  assert.equal(nextTrapIndex(0, -1, false), -1)
})

test('trap: a full Tab cycle over a mocked list visits each element once and returns to the start', () => {
  const list = ['close', 'name', 'ok']
  let i = 0, seen = []
  for (let n = 0; n < 6; n++) { const to = nextTrapIndex(list.length, i, false); i = to === null ? i + 1 : to; seen.push(list[i]) }
  assert.deepEqual(seen, ['name', 'ok', 'close', 'name', 'ok', 'close'])
})

test('initial focus rule: already inside > marked > field > first > panel', () => {
  assert.equal(pickInitialFocus({ alreadyInside: 'a', marked: 'm', field: 'f', first: 'x', panel: 'p' }), 'a')
  assert.equal(pickInitialFocus({ marked: 'm', field: 'f', first: 'x', panel: 'p' }), 'm')
  assert.equal(pickInitialFocus({ field: 'f', first: 'x', panel: 'p' }), 'f')
  assert.equal(pickInitialFocus({ first: 'x', panel: 'p' }), 'x')
  assert.equal(pickInitialFocus({ panel: 'p' }), 'p')
})

test('inertness: every body child except the dialog host and non-rendered tags', () => {
  const kids = [{ tag: 'DIV' }, { tag: 'script' }, { tag: 'DIV', isHost: true }, { tag: 'STYLE' }, { tag: 'DIV' }]
  assert.deepEqual(inertTargets(kids), [0, 4])
})

test('stacked dialogs: only the top one answers Escape', () => {
  let s = pushDialog(pushDialog([], 'a'), 'b')
  assert.ok(isTop(s, 'b') && !isTop(s, 'a'))
  s = popDialog(s, 'b')
  assert.ok(isTop(s, 'a'))
  assert.ok(!isTop([], 'a'))
})

test('the focusable selector covers links, buttons, fields, summaries and tabindex', () => {
  for (const x of ['a[href]', 'button', 'input', 'select', 'textarea', 'summary', 'tabindex']) assert.ok(FOCUSABLE_SELECTOR.includes(x), x)
})

test('motion: reduced preference turns chart animation off and scrolling to auto; unknown environments animate', () => {
  const reduce = { matchMedia: () => ({ matches: true }) }
  const normal = { matchMedia: () => ({ matches: false }) }
  assert.equal(prefersReducedMotion(reduce), true)
  assert.equal(chartAnimation(reduce), false)
  assert.equal(scrollBehavior(reduce), 'auto')
  assert.equal(chartAnimation(normal), true)
  assert.equal(scrollBehavior(normal), 'smooth')
  assert.equal(prefersReducedMotion({}), false)
  assert.equal(prefersReducedMotion({ matchMedia() { throw new Error('x') } }), false)
})
