import test from 'node:test'
import assert from 'node:assert/strict'
import { filterRows, rowText, countNote, FILTER_MIN } from './rowFilter.js'

const rows = [
  { id: 'a1', rule: 'session_usd', meta: { mode: 'shadow' }, tags: ['cost', 'budget'] },
  { id: 'b2', rule: 'pii_block', meta: { mode: 'block' }, tags: ['safety'] },
  { id: 'c3', rule: 'tool_gate', meta: null, tags: [] },
]

test('every word must match, in any field and any order, ignoring case', () => {
  assert.deepEqual(filterRows(rows, 'USD shadow', ['rule', 'meta.mode']).map(r => r.id), ['a1'])
  assert.deepEqual(filterRows(rows, 'block pii', ['rule', 'meta.mode']).map(r => r.id), ['b2'])
  assert.deepEqual(filterRows(rows, 'zzz', ['rule']), [])
})

test('an empty query keeps every row; bad input is safe', () => {
  assert.equal(filterRows(rows, '', ['rule']).length, 3)
  assert.equal(filterRows(rows, '   ', ['rule']).length, 3)
  assert.deepEqual(filterRows(null, 'x', ['rule']), [])
})

test('fields can be dotted paths, functions and arrays; missing values never throw', () => {
  assert.deepEqual(filterRows(rows, 'safety', [r => r.tags]).map(r => r.id), ['b2'])
  assert.deepEqual(filterRows(rows, 'shadow', ['meta.mode']).map(r => r.id), ['a1'])
  assert.equal(rowText({ a: { b: null } }, ['a.b.c', 'nope']).includes('undefined'), false)
})

test('the count note and the minimum', () => {
  assert.equal(countNote(3, 40), 'Showing 3 of 40')
  assert.equal(countNote(1, 1), '1 row')
  assert.equal(countNote(5, 5, 'rule'), '5 rules')
  assert.equal(FILTER_MIN, 10)
})
