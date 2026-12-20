import test from 'node:test'
import assert from 'node:assert/strict'
import { pageWhy, PAGE_WHY } from './pageWhy.js'
import { PAGE_NAMES } from '../shell.js'

test('every named page has a note, and a workspace prefix, query and trailing slash are ignored', () => {
  for (const p of Object.keys(PAGE_NAMES)) {
    if (p.startsWith('/classic') || ['/agent-run', '/handoffs', '/trace'].includes(p)) continue
    assert.ok(PAGE_WHY[p], `no note for ${p}`)
  }
  assert.equal(pageWhy('/w/ws_a/topology'), PAGE_WHY['/topology'])
  assert.equal(pageWhy('/topology/?run=1'), PAGE_WHY['/topology'])
  assert.equal(pageWhy('/w/ws_a'), PAGE_WHY['/'])
  assert.equal(pageWhy('/nope'), null)
  assert.equal(pageWhy(undefined), null)
})

test('every note says what the page tells you and when to open it', () => {
  for (const [p, v] of Object.entries(PAGE_WHY)) {
    assert.ok(v.why.length > 20 && v.when.length > 10, p)
  }
})
