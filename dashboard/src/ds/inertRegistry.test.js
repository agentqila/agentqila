import test from 'node:test'
import assert from 'node:assert/strict'
import { createInertRegistry } from './inertRegistry.js'
import { tipReduce, tipVisible, TIP_START } from './tipState.js'

// a mock element: only the four attribute methods the registry may use
const el = (attrs = {}) => {
  const a = new Map(Object.entries(attrs))
  return { getAttribute: (k) => (a.has(k) ? a.get(k) : null), setAttribute: (k, v) => a.set(k, String(v)), removeAttribute: (k) => a.delete(k), hasAttribute: (k) => a.has(k), snap: () => Object.fromEntries(a) }
}
const blocked = (e) => e.hasAttribute('inert') && e.getAttribute('aria-hidden') === 'true'
const free = (e) => !e.hasAttribute('inert') && !e.hasAttribute('aria-hidden')

// layer = what DialogLayer does: block every element in `others`, which for dialog n is the page plus the hosts below it
function stackOf(reg, root, hosts) {
  const open = []
  return {
    open(i) { open.push({ i, els: [root, ...hosts.slice(0, i)] }); reg.acquire(open[open.length - 1].els) },
    close(i) { const k = open.findIndex((l) => l.i === i); reg.release(open[k].els); open.splice(k, 1) },
  }
}

test('A then B open, close A then B: the page is free only after the last close', () => {
  const reg = createInertRegistry(), root = el(), A = el(), B = el()
  const s = stackOf(reg, root, [A, B])
  s.open(0); assert.ok(blocked(root))
  s.open(1); assert.ok(blocked(root) && blocked(A) && free(B))
  s.close(0); assert.ok(blocked(root), 'B is still open: the page stays inert')
  s.close(1); assert.ok(free(root))
})

test('A then B open, close B then A: A becomes interactive again when the top closes', () => {
  const reg = createInertRegistry(), root = el(), A = el(), B = el()
  const s = stackOf(reg, root, [A, B])
  s.open(0); s.open(1)
  s.close(1); assert.ok(free(A) && blocked(root))
  s.close(0); assert.ok(free(root))
})

test('three layers closed in every order leave the page exactly as it was', () => {
  const orders = [[0, 1, 2], [0, 2, 1], [1, 0, 2], [1, 2, 0], [2, 0, 1], [2, 1, 0]]
  for (const order of orders) {
    const reg = createInertRegistry(), root = el({ class: 'x' }), hosts = [el(), el(), el()]
    const s = stackOf(reg, root, hosts)
    s.open(0); s.open(1); s.open(2)
    for (const i of order) s.close(i)
    assert.deepEqual(root.snap(), { class: 'x' }, `order ${order}`)
  }
})

test('original attributes come back exactly: an element already aria-hidden stays so; one already inert stays inert', () => {
  const reg = createInertRegistry()
  const hidden = el({ 'aria-hidden': 'true' }), polite = el({ 'aria-hidden': 'false' }), inertAlready = el({ inert: '' })
  const all = [hidden, polite, inertAlready]
  reg.acquire(all); reg.acquire(all)
  all.forEach((e) => assert.ok(blocked(e)))
  reg.release(all); all.forEach((e) => assert.ok(blocked(e)))
  reg.release(all)
  assert.deepEqual(hidden.snap(), { 'aria-hidden': 'true' })
  assert.deepEqual(polite.snap(), { 'aria-hidden': 'false' })
  assert.deepEqual(inertAlready.snap(), { inert: '' })
})

test('re-open after a full close blocks and restores again; a double release is harmless', () => {
  const reg = createInertRegistry(), root = el()
  reg.acquire([root]); reg.release([root])
  assert.ok(free(root))
  reg.acquire([root]); assert.ok(blocked(root))
  reg.release([root]); reg.release([root])
  assert.ok(free(root))
  reg.acquire([root]); assert.ok(blocked(root), 'a stray extra release did not break the next open')
  reg.release([root]); assert.ok(free(root))
})

test('unmount while open (release without close ordering) restores; nothing is left tracked', () => {
  const reg = createInertRegistry(), root = el(), A = el()
  reg.acquire([root]); reg.acquire([root, A])
  reg.release([root, A])
  assert.ok(blocked(root) && free(A))
  reg.release([root])
  assert.ok(free(root))
  assert.equal(reg.size(), 0)
})

test('tip: hover or focus shows it; Escape hides it until the pointer and focus have both left', () => {
  let s = TIP_START
  s = tipReduce(s, 'enter'); assert.ok(tipVisible(s))
  s = tipReduce(s, 'focus'); s = tipReduce(s, 'escape'); assert.ok(!tipVisible(s))
  s = tipReduce(s, 'leave'); assert.ok(!tipVisible(s), 'still focused: stays dismissed')
  s = tipReduce(s, 'blur'); assert.ok(!tipVisible(s))
  s = tipReduce(s, 'enter'); assert.ok(tipVisible(s), 'a new visit shows it again')
})

test('tip: click pins it open, a second click closes it and focus does not reopen it until blur', () => {
  let s = tipReduce(TIP_START, 'focus')
  assert.ok(tipVisible(s))
  s = tipReduce(s, 'click'); assert.ok(tipVisible(s) && s.open)
  s = tipReduce(s, 'click'); assert.ok(!tipVisible(s))
  s = tipReduce(s, 'focus'); assert.ok(!tipVisible(s))
  s = tipReduce(s, 'blur'); s = tipReduce(s, 'focus'); assert.ok(tipVisible(s))
})

test('tip: Escape on a tip that is not showing does nothing; an outside press closes a pinned tip', () => {
  assert.deepEqual(tipReduce(TIP_START, 'escape'), TIP_START)
  let s = tipReduce(TIP_START, 'click')
  s = tipReduce(s, 'outside'); assert.ok(!tipVisible(s))
})
