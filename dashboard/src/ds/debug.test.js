import test from 'node:test'
import assert from 'node:assert/strict'
import { ACTION_LABEL, actionNeedsConfirm, addBreakpoint, breakLabel, buildBreakpoint, errorText, fmtAge, fmtBytes, fmtEstCost,
  heldRow, panelState, pollState, removeBreakpoint } from './debug.js'

test('poll status: 404 hides the card, 403 is denied', () => {
  assert.equal(pollState(404), 'off')
  assert.equal(pollState(403), 'denied')
  assert.equal(pollState(200), 'ok')
  assert.equal(pollState(503), 'unavailable')
  assert.equal(pollState(401), 'denied')
})

test('error text is short and uses the reason', () => {
  assert.equal(errorText(403, { error: 'forbidden', reason: 'no_grant' }), 'Not allowed: no_grant')
  assert.equal(errorText(404, { error: 'not_found' }), 'Request is no longer held')
  assert.equal(errorText(503, {}), 'Audit trail unavailable')
  assert.equal(errorText(400, { error: 'invalid_breakpoints', errors: ['metric not available'] }), 'metric not available')
  assert.equal(errorText(500, null), 'Request failed (HTTP 500)')
})

test('formatters', () => {
  assert.equal(fmtAge(7.9), '7s')
  assert.equal(fmtAge(75), '1m 15s')
  assert.equal(fmtAge(undefined), '?')
  assert.equal(fmtBytes(512), '512 B')
  assert.equal(fmtBytes(2048), '2.0 KB')
  assert.equal(fmtEstCost(0.0012), '≈$0.0012')
  assert.equal(fmtEstCost(1.5), '≈$1.50')
  assert.equal(fmtEstCost(null), '?')
})

test('a held row shows no content unless the API returned it', () => {
  const h = { id: 'h1', model: 'm', held_for_s: 3, timeout_in_s: 117, bytes_sent: 4096, est_cost_usd: 0.05, guard_verdict: 'warn',
    guard_rules: ['r1'], reason: { breakpoint_id: 'b', kind: 'when', detail: 'condition matched' } }
  const r = heldRow(h)
  assert.deepEqual([r.reason, r.age, r.size, r.cost, r.verdict, r.verdictTone, r.rules, r.content],
    ['when: b', '3s', '4.0 KB', '≈$0.05', 'warn', 'warn', ['r1'], null])
  assert.equal(heldRow({ ...h, content: 'hello' }).content, 'hello')
  assert.equal(heldRow({ id: 'x', reason: { kind: 'step' } }).reason, 'step')
  assert.equal(heldRow({}).verdict, 'ok')
})

test('buildBreakpoint: fixed, conditional and invalid forms', () => {
  assert.deepEqual(buildBreakpoint({ kind: 'tool_call' }), { id: 'ui-1', scope: 'all', on: 'tool_call' })
  assert.equal(buildBreakpoint({ kind: 'every_request' }, ['ui-1']).id, 'ui-2')
  assert.deepEqual(buildBreakpoint({ kind: 'when', metric: 'session.cost_usd', op: '>=', value: '0.5' }),
    { id: 'ui-1', scope: 'all', on: 'when', when: { metric: 'session.cost_usd', op: '>=', value: 0.5 } })
  assert.equal(buildBreakpoint({ kind: 'when', metric: 'tool.name', op: '==', value: 'Bash' }).when.value, 'Bash')
  assert.equal(buildBreakpoint({ kind: 'when', metric: 'request.is_subagent', op: '==', value: 'true' }).when.value, true)
  assert.match(buildBreakpoint({ kind: 'when', metric: 'session.cost_usd', op: '>=', value: 'abc' }).error, /number/)
  assert.match(buildBreakpoint({ kind: 'when', metric: 'nope', op: '>=', value: '1' }).error, /metric/)
  assert.match(buildBreakpoint({ kind: 'when', metric: 'session.turns', op: '=~', value: '1' }).error, /operator/)
  assert.match(buildBreakpoint({ kind: 'x' }).error, /type/)
})

test('breakpoint list helpers and labels', () => {
  const a = { id: 'a', on: 'every_request' }
  const b = { id: 'b', on: 'when', when: { metric: 'session.turns', op: '>', value: 3 } }
  assert.deepEqual(removeBreakpoint(addBreakpoint([a], b), 'a'), [b])
  assert.deepEqual(addBreakpoint(null, a), [a])
  assert.equal(breakLabel(a), 'every request')
  assert.equal(breakLabel(b), 'session.turns > 3')
})

test('only reject and stop need a confirmation', () => {
  assert.deepEqual(Object.keys(ACTION_LABEL), ['continue', 'step', 'reject', 'stop'])
  assert.deepEqual(Object.keys(ACTION_LABEL).filter(actionNeedsConfirm), ['reject', 'stop'])
})

test('panel state per poll result', () => {
  assert.equal(panelState({ state: 'off', loaded: false }), 'hidden')
  assert.equal(panelState({ state: 'denied', loaded: false }), 'denied')
  assert.equal(panelState({ state: null, loaded: false }), 'loading')
  assert.equal(panelState({ state: 'unavailable', loaded: false }), 'error')
  assert.equal(panelState({ state: 'ok', loaded: true, paused: [] }), 'empty')
  assert.equal(panelState({ state: 'ok', loaded: true, paused: [{}] }), 'list')
  assert.equal(panelState({ state: 'unavailable', loaded: true, paused: [{}] }), 'error')
})
