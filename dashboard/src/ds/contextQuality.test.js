import test from 'node:test'
import assert from 'node:assert/strict'
import { sectionOfKind, sizeSections, removedRows, removedHeadline, BANDS } from './contextQuality.js'

test('kinds map to window sections; tool and mcp are tool results', () => {
  assert.equal(sectionOfKind('system'), 'system'); assert.equal(sectionOfKind('history'), 'history')
  assert.equal(sectionOfKind('tool'), 'tool_results'); assert.equal(sectionOfKind('mcp'), 'tool_results')
  assert.equal(sectionOfKind('rag'), 'other'); assert.equal(sectionOfKind(undefined), 'other')
})
test('size per section sums sources, shares add up, empty other is dropped', () => {
  const r = sizeSections([{ kind: 'system', name: 'x', content: 100, pieces: 1 }, { kind: 'tool', name: 'Bash', content: 300, pieces: 3 },
    { kind: 'mcp', name: 'gh', content: 100, pieces: 1 }, { kind: 'history', name: 'user', content: 500, pieces: 10 }])
  assert.equal(r.total, 1000)
  assert.deepEqual(r.rows.map((x) => x.id), ['system', 'history', 'tool_results'])
  assert.equal(r.rows.find((x) => x.id === 'tool_results').content, 400)
  assert.equal(r.rows.find((x) => x.id === 'tool_results').pct, 40)
  assert.equal(r.rows.find((x) => x.id === 'system').note, '1 piece')
})
test('size per section with no pieces: zero total, zero shares, no NaN', () => {
  const r = sizeSections(null)
  assert.equal(r.total, 0); assert.ok(r.rows.every((x) => x.pct === 0 && x.note === 'none in this request'))
})
test('removed rows keep strategies that removed something, with labels', () => {
  const r = removedRows([{ component: 'a', saved: 30, pct: 75, changed: 2, protected: 1 }, { component: 'b', saved: 0 }, { component: 'c', saved: 10, pct: 25 }], { a: 'Trim' })
  assert.deepEqual(r.rows.map((x) => [x.label, x.saved]), [['Trim', 30], ['c', 10]]); assert.equal(r.total, 40)
  assert.equal(removedRows(undefined).rows.length, 0)
})
test('headline', () => {
  assert.equal(removedHeadline(0, 5), 'Nothing removed'); assert.match(removedHeadline(62000, 31), /62,000 removed, 31%/)
})
test('three bands', () => { assert.deepEqual(BANDS.map((b) => b.id), ['start', 'middle', 'end']) })
