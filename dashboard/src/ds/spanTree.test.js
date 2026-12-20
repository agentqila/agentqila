import test from 'node:test'
import assert from 'node:assert/strict'
import { MAX_ROWS, breadcrumb, flattenVisible, fromList, indent, keyAction, kindInfo, readMode, toggle, withChildren, writeMode } from './spanTree.js'

const list = [
  { span_id: 'c1', kind: 'conversation', name: 'conv', child_count: 2, call_count: 0, lineage: { kind: 'conversation' } },
  { span_id: 'c2', name: 'lone', child_count: 0 },
]
const treeOf = (id, children, extra = {}) => ({ span_id: id, kind: 'conversation', name: id, child_count: children.length, children_loaded: true, has_more: false, children, ...extra })
const leaf = (id, kind, parent, count = 0) => ({ span_id: id, parent_id: parent, kind, name: id, child_count: count, children_loaded: false, has_more: false, children: [], extra: { call_count: 3 } })

test('kinds have an icon and a word, unknown kinds still get both', () => {
  for (const k of ['conversation', 'run', 'agent', 'tool']) assert.ok(kindInfo(k).icon && kindInfo(k).label)
  assert.equal(kindInfo('weird').label, 'weird')
  assert.ok(kindInfo('').icon)
})

test('indent grows by depth and is capped', () => {
  assert.equal(indent(0), 0)
  assert.equal(indent(2), 32)
  assert.equal(indent(500), indent(12))
  assert.equal(indent(-3), 0)
})

test('collapsed: only the first level; expanded and loaded: children indented one deeper', () => {
  let st = fromList(list)
  let { rows } = flattenVisible(st, new Set())
  assert.deepEqual(rows.map(r => [r.id, r.depth, r.hasChildren]), [['c1', 0, true], ['c2', 0, false]])
  st = withChildren(st, treeOf('c1', [leaf('r1', 'run', 'c1', 1), leaf('r2', 'run', 'c1')]))
  rows = flattenVisible(st, new Set(['c1'])).rows
  assert.deepEqual(rows.map(r => [r.id, r.depth]), [['c1', 0], ['r1', 1], ['r2', 1], ['c2', 0]])
  assert.equal(rows[0].expanded, true)
  assert.equal(rows[1].node.kind, 'run')
  // an expanded node whose children were not read yet shows no rows below it (the page loads them)
  assert.equal(flattenVisible(fromList(list), new Set(['c1'])).rows.length, 2)
  assert.equal(flattenVisible(st, new Set()).rows.length, 2)
})

test('a second level expands from a later read', () => {
  let st = withChildren(fromList(list), treeOf('c1', [leaf('r1', 'run', 'c1', 1)]))
  st = withChildren(st, { ...leaf('r1', 'run', 'c1', 1), children_loaded: true, children: [leaf('a1', 'agent', 'r1')] })
  const rows = flattenVisible(st, new Set(['c1', 'r1'])).rows
  assert.deepEqual(rows.map(r => r.id), ['c1', 'r1', 'a1', 'c2'])
  assert.equal(rows[2].depth, 2)
})

test('the row cap holds and says so', () => {
  const many = Array.from({ length: 450 }, (_, i) => ({ span_id: 's' + i, name: 'x' }))
  const { rows, truncated } = flattenVisible(fromList(many), new Set())
  assert.equal(rows.length, MAX_ROWS)
  assert.equal(truncated, true)
  assert.equal(flattenVisible(fromList(many.slice(0, 5)), new Set()).truncated, false)
})

test('a cycle in the loaded data does not loop', () => {
  let st = fromList([{ span_id: 'a', child_count: 1 }])
  st = withChildren(st, treeOf('a', [{ ...leaf('b', 'run', 'a', 1), children_loaded: true, children: [leaf('a', 'run', 'b', 1)] }]))
  const rows = flattenVisible(st, new Set(['a', 'b'])).rows
  assert.ok(rows.length <= 3)
})

test('has_more is carried to the row', () => {
  const st = withChildren(fromList(list), treeOf('c1', [leaf('r1', 'run', 'c1')], { has_more: true }))
  assert.equal(flattenVisible(st, new Set(['c1'])).rows[0].more, true)
})

test('toggle adds and removes without changing the input', () => {
  const a = new Set(['x'])
  const b = toggle(a, 'y')
  assert.deepEqual([...a], ['x'])
  assert.deepEqual([...b].sort(), ['x', 'y'])
  assert.deepEqual([...toggle(b, 'x')], ['y'])
})

test('keys: arrows move, right expands then enters, left collapses then goes to the parent, enter selects', () => {
  const st = withChildren(fromList(list), treeOf('c1', [leaf('r1', 'run', 'c1')]))
  const closed = flattenVisible(st, new Set()).rows
  const open = flattenVisible(st, new Set(['c1'])).rows
  assert.deepEqual(keyAction(closed, 0, 'ArrowRight'), { type: 'expand', index: 0 })
  assert.deepEqual(keyAction(open, 0, 'ArrowRight'), { type: 'focus', index: 1 })
  assert.deepEqual(keyAction(open, 0, 'ArrowLeft'), { type: 'collapse', index: 0 })
  assert.deepEqual(keyAction(open, 1, 'ArrowLeft'), { type: 'focus', index: 0 })
  assert.deepEqual(keyAction(open, 0, 'ArrowDown'), { type: 'focus', index: 1 })
  assert.equal(keyAction(open, 2, 'ArrowDown'), null)
  assert.equal(keyAction(open, 0, 'ArrowUp'), null)
  assert.deepEqual(keyAction(open, 1, 'Enter'), { type: 'select', index: 1 })
  assert.deepEqual(keyAction(open, 1, 'End'), { type: 'focus', index: 2 })
  assert.equal(keyAction(open, 1, 'x'), null)
  assert.equal(keyAction([], 0, 'Enter'), null)
})

test('breadcrumb: ancestors root first, then the span itself as current', () => {
  const span = { span_id: 't', kind: 'tool', name: 'Read', path: [{ span_id: 'c', kind: 'conversation', name: 'conv' }, { span_id: 'r', kind: 'run', name: 'the-run' }] }
  const b = breadcrumb(span)
  assert.deepEqual(b.map(x => [x.kind, x.span_id, x.current]), [['conversation', 'c', false], ['run', 'r', false], ['tool', 't', true]])
  assert.deepEqual(breadcrumb(null, 'abcdef123456').map(x => [x.span_id, x.current]), [['abcdef123456', true]])
  assert.equal(breadcrumb({ span_id: 'z' }).length, 1)
})

test('the remembered mode defaults to tree and survives blocked storage', () => {
  const store = (() => { const m = {}; return { getItem: k => (k in m ? m[k] : null), setItem: (k, v) => { m[k] = v } } })()
  assert.equal(readMode(store), 'tree')
  writeMode(store, 'flat')
  assert.equal(readMode(store), 'flat')
  writeMode(store, 'tree')
  assert.equal(readMode(store), 'tree')
  const blocked = { getItem() { throw new Error('no') }, setItem() { throw new Error('no') } }
  assert.equal(readMode(blocked), 'tree')
  assert.doesNotThrow(() => writeMode(blocked, 'flat'))
  assert.equal(readMode(null), 'tree')
})
