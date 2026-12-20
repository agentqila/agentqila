import test from 'node:test'
import assert from 'node:assert/strict'
import * as t from './tracesLoad.js'

const H = o => ({ get: k => (k in o ? o[k] : null) })
const call = (i) => ({ packet_id: `p${i}`, timestamp: `2026-12-01T10:00:${String(i).padStart(2, '0')}+00:00` })

test('page sizes stay small', () => {
  assert.ok(t.PAGE_CALLS <= 200 && t.PAGE_MESSAGES <= 100)
})

test('pageInfo reads the paging headers; no cursor when nothing is older', () => {
  assert.deepEqual(t.pageInfo(H({ 'X-Has-More': '1', 'X-Next-Before': 'a|b' })), { more: true, before: 'a|b' })
  assert.deepEqual(t.pageInfo(H({ 'X-Has-More': '0', 'X-Next-Before': 'a|b' })), { more: false, before: '' })
  assert.deepEqual(t.pageInfo(H({})), { more: false, before: '' })
  assert.deepEqual(t.pageInfo(null), { more: false, before: '' })
})

test('a tick reloads the calls only when the open span changed', () => {
  const span = { call_count: 3, end_time: null, total_input_tokens: 10, total_output_tokens: 4 }
  const shown = { shownSpanId: 's1', shownSignature: t.spanSignature(span) }
  assert.equal(t.shouldReloadCalls(shown, 's1', { ...span }), false, 'same row: no request')
  assert.equal(t.shouldReloadCalls(shown, 's1', { ...span, call_count: 4 }), true)
  assert.equal(t.shouldReloadCalls(shown, 's1', { ...span, end_time: '2026-12-01T10:00:00Z' }), true)
  assert.equal(t.shouldReloadCalls(shown, 's2', span), true, 'another span')
  assert.equal(t.shouldReloadCalls({ shownSpanId: null, shownSignature: '' }, 's1', span), true, 'nothing read yet')
  assert.equal(t.shouldReloadCalls(shown, '', null), false)
  assert.equal(t.spanSignature(null), '')
})

test('refreshing the newest page keeps older rows already loaded; loading older rows never duplicates', () => {
  const cur = [1, 2, 3, 4, 5].map(call)
  const fresh = [4, 5, 6].map(call)
  assert.deepEqual(t.mergeNewest(cur, fresh).map(c => c.packet_id), ['p1', 'p2', 'p3', 'p4', 'p5', 'p6'])
  assert.deepEqual(t.mergeNewest(cur, []).map(c => c.packet_id), ['p1', 'p2', 'p3', 'p4', 'p5'])
  assert.deepEqual(t.prependOlder([4, 5].map(call), [2, 3, 4].map(call)).map(c => c.packet_id), ['p2', 'p3', 'p4', 'p5'])
})

test('picker label uses call_count from the span list', () => {
  assert.equal(t.spanLabel({ span_id: 'abc', agent_id: 'claude_code', call_count: 7 }), 'abc — claude_code (7 calls)')
  assert.equal(t.spanLabel({ span_id: 'abc' }), 'abc')
})
