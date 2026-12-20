import test from 'node:test'
import assert from 'node:assert/strict'
import { debugAttention, debugPageState, groupBreakpoints, groupHeld, scopeInfo, STATE_TEXT } from './debugPage.js'

const H = [
  { id: 'h1', run_id: 'aaaaaaaa-1111', held_for_s: 10, timeout_in_s: 100, est_cost_usd: 0.5, reason: { kind: 'break', breakpoint_id: 'b1' }, guard_verdict: 'ok', turn: 3 },
  { id: 'h2', run_id: 'aaaaaaaa-1111', held_for_s: 40, timeout_in_s: 20, est_cost_usd: 0.25, reason: { kind: 'step' }, guard_verdict: 'ok' },
  { id: 'h3', run_id: 'bbbbbbbb-2222', held_for_s: 5, timeout_in_s: 90, reason: { kind: 'break' }, guard_verdict: 'warn', guard_rules: ['r1'] },
  { id: 'h4', held_for_s: 99, timeout_in_s: 90, reason: { kind: 'break' } },
  null,
]

test('debug page state: 404 is off, 401 and 403 are local denials, never a sign-out state', () => {
  assert.equal(debugPageState(undefined, false), 'loading')
  assert.equal(debugPageState(404, true), 'off')
  assert.equal(debugPageState(403, true), 'denied')
  assert.equal(debugPageState(401, true), 'denied')
  assert.equal(debugPageState(200, true), 'ok')
  assert.equal(debugPageState(503, true), 'unavailable')
  assert.equal(debugPageState(undefined, true), 'unavailable')
  for (const k of ['off', 'denied', 'unavailable']) assert.ok(STATE_TEXT[k])
})

test('held requests group by run, longest-held run first, with totals only from numbers present', () => {
  const g = groupHeld(H)
  assert.deepEqual(g.map(x => x.label), ['(no run)', 'aaaaaaaa', 'bbbbbbbb'])
  const a = g.find(x => x.label === 'aaaaaaaa')
  assert.equal(a.count, 2); assert.equal(a.oldest_s, 40); assert.equal(a.est_cost_usd, 0.75)
  assert.equal(a.items[0].turn, 3); assert.equal(a.items[1].turn, null)
  assert.equal(g.find(x => x.label === 'bbbbbbbb').est_cost_usd, null)
  assert.deepEqual(groupHeld(undefined), [])
})

test('breakpoint scopes: widest first, with the privilege each needs', () => {
  assert.equal(scopeInfo('all').needs, 'organization')
  assert.equal(scopeInfo({ agent: 'planner' }).label, 'Agent planner')
  assert.equal(scopeInfo({ run: 'abcdef123456' }).label, 'Run abcdef12')
  assert.equal(scopeInfo({}).kind, 'other')
  const bps = [{ id: '1', scope: { run: 'abcdef123456' } }, { id: '2', scope: 'all' }, { id: '3', scope: { agent: 'x' } }, { id: '4', scope: 'all' }, null]
  const g = groupBreakpoints(bps)
  assert.deepEqual(g.map(x => x.kind), ['all', 'agent', 'run'])
  assert.equal(g[0].items.length, 2)
  assert.deepEqual(groupBreakpoints(null), [])
})

test('attention: near timeout is high, a guard verdict is medium, and the total is last', () => {
  const items = debugAttention(groupHeld(H))
  assert.equal(items.find(i => i.id === 'exp-h2').severity, 'high')
  assert.equal(items.find(i => i.id === 'guard-h3').severity, 'medium')
  assert.equal(items.at(-1).id, 'held-total'); assert.match(items.at(-1).title, /4 requests are held across 3 runs/)
  assert.equal(items.find(i => i.id === 'exp-h2').action.to, '/runs/aaaaaaaa-1111')
  assert.deepEqual(debugAttention([]), [])
})
