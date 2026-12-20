'use strict'
const { test } = require('node:test')
const assert = require('node:assert/strict')
const { loadNative } = require('../catalog')
const { Debugger, authorize } = require('../debug')

const NODES = [{ id: 'org_default', name: 'Acme' }, { id: 'cat_finance', parent: 'org_default', name: 'Finance' }, { id: 'ns_payroll', parent: 'cat_finance', name: 'Payroll' }]
const WS = { workspaces: [{ id: 'ws_fin', name: 'Finance' }], bindings: [{ workspace: 'ws_fin', catalog: 'cat_finance' }] }
const ALL = [{ id: 'all', scope: 'all', on: 'every_request' }]
const GRANT = { allowed: true, reason: 'grant' }
const facts = (turn, over = {}) => ({ run_id: 'r1', session: 's1', model: 'claude-opus-5', turn, bytes_original: 100, bytes_sent: 80, ...over })

let t = 1000
const clock = () => t
const armed = (cfg = {}) => {
  const d = new Debugger(undefined, clock)
  assert.equal(d.configure({ enabled: true, ...cfg }).ok, true)
  assert.equal(d.setBreakpoints(ALL, 'ann', 'grant').count, 1)
  return d
}

test('exports_the_debug_surface', () => {
  const n = loadNative()
  assert.equal(typeof n.NativeDebugger, 'function')
  assert.equal(typeof n.debugAuthorize, 'function')
  for (const m of ['configure', 'planBreakpoints', 'setBreakpoints', 'breakpoints', 'admit', 'poll', 'targetOf', 'heldTargets', 'list', 'resolve', 'recordDenied', 'takeCheckpoint', 'recordCheckpoint', 'drainEvents', 'session']) {
    assert.equal(typeof n.NativeDebugger.prototype[m], 'function', m)
  }
})

test('off_by_default_passes', () => {
  const d = new Debugger(undefined, clock)
  assert.equal(d.admit(facts(1)).decision, 'pass')
  assert.deepEqual(d.list(), [])
})

test('step_lets_exactly_one_request_through_then_holds_again', () => {
  const d = armed()
  const held = d.admit(facts(1), { owner: 'ann', workspace: 'ws_fin', namespace: 'ns_payroll' })
  assert.equal(held.decision, 'hold')
  assert.equal(d.poll(held.id).state, 'waiting')
  assert.equal(d.resolve(held.id, 'step', 'ann', GRANT).ok, true)
  assert.deepEqual([d.poll(held.id).state, d.poll(held.id).state], ['released', 'gone'])
  d.setBreakpoints([], 'ann', 'grant')
  const next = d.admit(facts(2))
  assert.deepEqual([next.decision, next.reason.kind], ['hold', 'step'])
  d.resolve(next.id, 'continue', 'ann', GRANT)
  assert.equal(d.poll(next.id).action, 'forward')
  assert.equal(d.admit(facts(3)).decision, 'pass')
})

test('stop_gives_a_checkpoint_draft_once_and_the_release_a_debug_hold_step', () => {
  const d = armed()
  const held = d.admit(facts(1), { owner: 'ann', workspace: 'ws_fin', namespace: 'ns_payroll' })
  assert.equal(d.resolve(held.id, 'stop', 'ann', GRANT).ok, true)
  const got = d.takeCheckpoint(held.id)
  assert.deepEqual([got.ok, got.draft.recipients, got.draft.items[0].source_name], [true, ['ann'], 'stop_checkpoint'])
  assert.equal(d.takeCheckpoint(held.id).error, 'not_found')
  d.recordCheckpoint(held.id, got.session, got.run_id, 'ann', got.draft.package_id)
  assert.ok(d.drainEvents().some((e) => e.kind === 'checkpoint' && e.reason === 'sealed'))
  const out = d.poll(held.id)
  assert.deepEqual([out.action, out.trace.component, out.trace.action], ['reject', 'debug_hold', 'blocked'])
})

test('a_conditional_break_holds_only_matching_requests', () => {
  const d = new Debugger(undefined, clock)
  d.configure({ enabled: true })
  const bp = [{ id: 'turn3', scope: 'all', on: 'when', when: { all: [{ metric: 'session.turns', op: '>=', value: 3 }, { metric: 'request.model', op: 'starts_with', value: 'claude-opus' }] } }]
  assert.equal(d.setBreakpoints(bp, 'ann', 'grant').ok, true)
  assert.equal(d.admit(facts(1)).decision, 'pass')
  assert.equal(d.admit(facts(2)).decision, 'pass')
  assert.equal(d.admit(facts(3)).decision, 'hold')
  assert.equal(d.admit(facts(4, { model: 'other' })).decision, 'pass', 'the model leg of the condition fails')
  assert.equal(d.admit(facts(5)).decision, 'hold')
})

test('invalid_breakpoints_say_why', () => {
  const d = new Debugger(undefined, clock)
  const r = d.planBreakpoints([{ id: 'x', scope: 'all', on: 'when', when: { metric: 'request.nope', op: '>', value: 1 } }])
  assert.equal(r.ok, false)
  assert.match(r.errors[0], /not available/)
})

test('timeout_rejects_and_the_limit_refuses', () => {
  const d = armed({ timeout_s: 30, max_paused: 1 })
  const held = d.admit(facts(1))
  assert.equal(d.admit(facts(2)).code, 'debug_limit')
  t += 31
  const out = d.poll(held.id)
  assert.deepEqual([out.action, out.code], ['reject', 'debug_timeout'])
})

test('an_unauthorised_resolve_changes_nothing_and_is_recorded', () => {
  const d = armed()
  const held = d.admit(facts(1))
  d.drainEvents()
  const r = d.resolve(held.id, 'continue', 'eve', { allowed: false, reason: 'no_grant' })
  assert.deepEqual([r.error, r.reason], ['unauthorised', 'no_grant'])
  assert.equal(d.poll(held.id).state, 'waiting')
  assert.deepEqual(d.drainEvents().map((e) => [e.kind, e.actor, e.reason]), [['denied', 'eve', 'no_grant']])
})

test('the_held_view_is_content_free_unless_asked', () => {
  const d = armed()
  d.admit(facts(1, { content: 'the prompt text' }))
  assert.ok(!JSON.stringify(d.list()).includes('the prompt text'))
  assert.ok(JSON.stringify(d.list(true)).includes('the prompt text'))
})

const person = (sub, role, grant) => ({
  sub, kind: 'user', role, groups: [], grants: grant ? [{ scope: grant[0], privilege: grant[1], via: null }] : [],
  memberships: [{ workspace: 'ws_fin', ws_role: 'user', via: null }],
})

test('authorize_is_a_catalog_decision', async () => {
  const n = loadNative()
  const snap = await n.CatalogSnapshot.build('shared', JSON.stringify(NODES), 1, JSON.stringify(WS))
  const ask = (chain, action = 'change', owner = 'ann') => authorize(snap, { action, workspace: 'ws_fin', namespace: 'ns_payroll', owner, chain })
  assert.deepEqual([ask([person('adm', 'admin')]).allowed, ask([person('adm', 'admin')]).reason], [true, 'org_admin'])
  assert.equal(ask([person('ann', 'operator')]).reason, 'owner')
  assert.equal(ask([person('vic', 'viewer')]).allowed, false)
  assert.equal(ask([person('vic', 'viewer', ['ns_payroll', 'read'])], 'read_paused').allowed, true)
  const agent = { ...person('asset_0123456789abcdef', 'admin'), kind: 'agent' }
  const viaViewer = ask([person('ann', 'viewer', ['ns_payroll', 'read']), agent])
  assert.deepEqual([viaViewer.allowed, viaViewer.chainFailed], [false, 0])
  assert.equal(authorize(snap, { nonsense: true }).allowed, false)
})
