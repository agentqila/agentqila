import test from 'node:test'
import assert from 'node:assert/strict'
import { MAX_ROWS, tableView } from './table.js'

const ROWS = [
  { id: 'a', name: 'Finance', members: 5, status: 'active' },
  { id: 'b', name: 'default', members: 12, status: 'active' },
  { id: 'c', name: 'Support', members: 7, status: 'archived' },
  { id: 'd', name: 'finance-eu', members: null, status: 'active' },
]

test('search is a case-insensitive substring over the given fields', () => {
  assert.deepEqual(tableView(ROWS, { query: 'FIN', fields: ['name'] }).rows.map(r => r.id), ['a', 'd'])
  assert.deepEqual(tableView(ROWS, { query: '  sup ', fields: ['name'] }).rows.map(r => r.id), ['c'])
  assert.deepEqual(tableView(ROWS, { query: 'archived', fields: ['name'] }).rows, [])
  // No fields: every value of the row is searched.
  assert.deepEqual(tableView(ROWS, { query: 'archived' }).rows.map(r => r.id), ['c'])
  assert.equal(tableView(ROWS, { query: '' }).total, 4)
})

test('filters keep rows whose value equals the selection; an empty selection filters nothing', () => {
  assert.deepEqual(tableView(ROWS, { filters: { status: 'archived' } }).rows.map(r => r.id), ['c'])
  assert.equal(tableView(ROWS, { filters: { status: '' } }).total, 4)
  assert.equal(tableView(ROWS, { filters: { status: null } }).total, 4)
  assert.deepEqual(tableView(ROWS, { query: 'fin', fields: ['name'], filters: { status: 'active' } }).rows.map(r => r.id), ['a', 'd'])
})

test('sorting is stable, case-insensitive for text, numeric for numbers, missing values last in both directions', () => {
  assert.deepEqual(tableView(ROWS, { sort: { key: 'name', dir: 'asc' } }).rows.map(r => r.id), ['b', 'a', 'd', 'c'])
  assert.deepEqual(tableView(ROWS, { sort: { key: 'members', dir: 'asc' } }).rows.map(r => r.id), ['a', 'c', 'b', 'd'])
  assert.deepEqual(tableView(ROWS, { sort: { key: 'members', dir: 'desc' } }).rows.map(r => r.id), ['b', 'c', 'a', 'd'])
  // Equal keys keep their input order, ascending and descending.
  assert.deepEqual(tableView(ROWS, { sort: { key: 'status', dir: 'asc' } }).rows.map(r => r.id), ['a', 'b', 'd', 'c'])
  assert.deepEqual(tableView(ROWS, { sort: { key: 'status', dir: 'desc' } }).rows.map(r => r.id), ['c', 'a', 'b', 'd'])
  assert.deepEqual(ROWS.map(r => r.id), ['a', 'b', 'c', 'd'], 'the input is not mutated')
})

test('pages are 1-based, 25 rows by default, and an out-of-range page is clamped', () => {
  const many = Array.from({ length: 60 }, (_, i) => ({ i }))
  const first = tableView(many)
  assert.equal(first.rows.length, 25)
  assert.equal(first.total, 60)
  assert.equal(first.pages, 3)
  assert.equal(first.page, 1)
  assert.deepEqual(tableView(many, { page: 3 }).rows.map(r => r.i), Array.from({ length: 10 }, (_, k) => 50 + k))
  assert.equal(tableView(many, { page: 99 }).page, 3)
  assert.equal(tableView(many, { page: 0 }).page, 1)
  assert.equal(tableView(many, { pageSize: 10 }).pages, 6)
  const empty = tableView([], {})
  assert.deepEqual(empty, { rows: [], total: 0, pages: 1, page: 1 })
  assert.deepEqual(tableView(null).rows, [])
})

test('at most 1,000 rows are considered', () => {
  const big = Array.from({ length: 1500 }, (_, i) => ({ i }))
  assert.equal(MAX_ROWS, 1000)
  const v = tableView(big, { pageSize: 25 })
  assert.equal(v.total, 1000)
  assert.equal(v.pages, 40)
})
