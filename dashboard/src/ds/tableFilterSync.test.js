import test from 'node:test'
import assert from 'node:assert/strict'
import { nextFilterQuery } from './rowFilter.js'

test('a new link filter (?rule= / ?tool= / ?alert= changed) replaces the query; typing is kept while it stays the same', () => {
  assert.equal(nextFilterQuery({ prevInitial: 'r1', initial: 'r2', query: 'r1' }), 'r2')
  assert.equal(nextFilterQuery({ prevInitial: 'r1', initial: 'r1', query: 'typed' }), 'typed')
  assert.equal(nextFilterQuery({ prevInitial: 'r1', initial: '', query: 'r1' }), '')
  assert.equal(nextFilterQuery({ prevInitial: '', initial: '', query: 'typed' }), 'typed')
})
