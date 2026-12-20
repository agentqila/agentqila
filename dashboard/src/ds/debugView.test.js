import test from 'node:test'
import assert from 'node:assert/strict'
import { ACTION_RESULT, ACTION_WORDS, SCOPE_CHOICES, TIMEOUT_NOTE, TRIGGER_CHOICES, breakpointCounts, breakpointState, breakpointWords, buildBreakpointV2,
  canManageDebug, canListDebug, deniedText, heldWhat, pageSummary, scopeChoices, setBreakpointEnabled } from './debugView.js'
import { REGISTER, registerProblems } from './capture/registry.js'

test('scope choices: namespace is listed but disabled with a reason; This run only inside a run', () => {
  const g = scopeChoices(false).map((s) => s.id), r = scopeChoices(true).map((s) => s.id)
  assert.deepEqual(g, ['all', 'namespace', 'agent', 'session']); assert.deepEqual(r, ['all', 'namespace', 'agent', 'session', 'run'])
  const ns = SCOPE_CHOICES.find((s) => s.id === 'namespace'); assert.ok(ns.disabled && ns.reason && ns.capture)
})

test('trigger choices: anomaly is disabled with a reason and a capture id that exists', () => {
  const a = TRIGGER_CHOICES.find((t) => t.id === 'anomaly'); assert.ok(a.disabled && a.reason)
  for (const c of [...SCOPE_CHOICES, ...TRIGGER_CHOICES].filter((x) => x.capture)) assert.ok(REGISTER.some((e) => e.id === c.capture), c.capture)
  assert.deepEqual(registerProblems(), [])
})

test('build breakpoint: scopes and triggers map to what the proxy accepts', () => {
  const t = buildBreakpointV2({ scope: 'all', trigger: 'tool_call' }, [])
  assert.deepEqual(t, { id: 'ui-1', scope: 'all', on: 'tool_call' })
  const c = buildBreakpointV2({ scope: 'agent', scopeValue: ' promo ', trigger: 'cost', value: '5' }, ['ui-1'])
  assert.deepEqual(c, { id: 'ui-2', scope: { agent: 'promo' }, on: 'when', when: { metric: 'request.est_cost_usd', op: '>', value: 5 } })
  const g = buildBreakpointV2({ scope: 'session', scopeValue: 'abc', trigger: 'guard_warn' }, [])
  assert.deepEqual(g.when, { metric: 'debug.guard_verdict', op: '==', value: 'warn' }); assert.deepEqual(g.scope, { session: 'abc' })
  assert.deepEqual(buildBreakpointV2({ scope: 'run', trigger: 'every_request' }, [], 'RUN').scope, { run: 'RUN' })
  const custom = buildBreakpointV2({ scope: 'all', trigger: 'when', metric: 'session.turns', op: '>=', customValue: '10' }, [])
  assert.deepEqual(custom.when, { metric: 'session.turns', op: '>=', value: 10 })
})

test('build breakpoint: refuses unsupported or incomplete choices with a reason', () => {
  assert.match(buildBreakpointV2({ scope: 'namespace', trigger: 'tool_call' }).error, /namespace/)
  assert.match(buildBreakpointV2({ scope: 'all', trigger: 'anomaly' }).error, /anomaly/)
  assert.match(buildBreakpointV2({ scope: 'agent', scopeValue: '', trigger: 'tool_call' }).error, /agent/)
  assert.match(buildBreakpointV2({ scope: 'all', trigger: 'cost', value: 'x' }).error, /number/)
  assert.match(buildBreakpointV2({ scope: 'all', trigger: 'cost', value: '-1' }).error, /number/)
  assert.match(buildBreakpointV2({ scope: 'run', trigger: 'tool_call' }, [], '').error, /run/)
  assert.match(buildBreakpointV2({ scope: 'all' }).error, /hold/); assert.match(buildBreakpointV2({}).error, /scope/)
  assert.match(buildBreakpointV2({ scope: 'all', trigger: 'when', metric: 'nope', op: '>', customValue: '1' }).error, /metric/)
})

test('breakpoint words, state and counts', () => {
  assert.deepEqual(breakpointWords({ scope: 'all', on: 'tool_call' }), { scope: 'Any run in the org', when: 'Before a tool call' })
  assert.equal(breakpointWords({ scope: { agent: 'promo' }, on: 'when', when: { metric: 'request.est_cost_usd', op: '>', value: 5 } }).when, 'Before a request estimated above $5')
  assert.equal(breakpointWords({ scope: { agent: 'promo' }, on: 'when', when: { metric: 'debug.guard_verdict', op: '==', value: 'warn' } }).when, 'On a guard warning')
  assert.equal(breakpointWords({ scope: { session: 'abcdefghij' }, on: 'every_request' }).scope, 'Session abcdefgh')
  assert.equal(breakpointWords({ scope: 'all', on: 'when', when: { metric: 'session.turns', op: '>=', value: 3 } }).when, 'When session.turns >= 3')
  assert.equal(breakpointState({ enabled: false }).label, 'Disabled'); assert.equal(breakpointState({}).label, 'Active')
  assert.equal(breakpointCounts([{}, {}, { enabled: false }]), '2 breakpoints active, 1 disabled.'); assert.equal(breakpointCounts([{}]), '1 breakpoint active.')
  const l = setBreakpointEnabled([{ id: 'a' }, { id: 'b' }], 'b', false); assert.equal(l[1].enabled, false); assert.equal(l[0].enabled, undefined)
})

test('held what-line uses only fields the held view carries', () => {
  const w = heldWhat({ model: 'claude-sonnet-5-5', est_input_tokens: 84210, est_cost_usd: 1.72, tool_name: 'Bash', tool_results: 2 })
  assert.equal(w, 'POST /v1/messages  model=sonnet-5-5  tokens_in=84,210  est_cost=$1.72  tool=Bash  tool_results=2')
  assert.equal(heldWhat({}), 'POST /v1/messages'); assert.match(heldWhat({ est_cost_usd: 0.004 }), /\$0\.0040/)
})

test('action words and results; the timeout note states the real default, not 10 minutes', () => {
  assert.equal(ACTION_WORDS.stop, 'Stop with checkpoint'); assert.match(ACTION_RESULT.stop, /checkpoint saved/); assert.equal(Object.keys(ACTION_RESULT).length, 4)
  assert.match(TIMEOUT_NOTE, /120 s/); assert.ok(!/10 minutes/.test(TIMEOUT_NOTE))
})

test('page summary: held count, active runs, breakpoint counts', () => {
  const groups = [{ run_id: 'a', count: 1 }, { run_id: 'b', count: 1 }]
  assert.equal(pageSummary(groups, [{}, {}, {}, { enabled: false }]), '2 requests are held across 2 active runs. 3 breakpoints active, 1 disabled.')
  assert.equal(pageSummary([{ run_id: 'a', count: 1 }], null), '1 request is held across 1 active run.')
  assert.equal(pageSummary([], []), '0 requests are held. 0 breakpoints active.')
})

test('manage permission: admin by user role or catalog role; denied text names the privilege', () => {
  assert.equal(canManageDebug('admin', null), true); assert.equal(canManageDebug('viewer', 'admin'), true); assert.equal(canManageDebug('viewer', 'member'), false); assert.equal(canManageDebug(undefined, undefined), false)
  assert.match(deniedText('viewer'), /signed in as viewer/); assert.match(deniedText(''), /manage/)
})

test('once loaded, the core\'s permissions decide the debug controls (not the role string)', () => {
  assert.equal(canManageDebug('viewer', 'admin', ['read', 'run.debug.control']), true)
  assert.equal(canManageDebug('admin', 'admin', ['read', 'run.debug.list']), false)
  assert.equal(canListDebug(['read']), false); assert.equal(canListDebug(['run.debug.list']), true); assert.equal(canListDebug(null), true)
})

import { activityLine, agoText, runActivity, FINISHED_RULE, WHERE_DEBUG_LIVES } from './runDebug.js'
const fmt = { fmtWhen: (iso) => `W(${iso.slice(0, 10)})`, fmtDuration: (s) => `${Math.round(s / 3600)} h` }

test('ago text: just now, minutes, hours, days; unknown is empty', () => {
  const now = Date.parse('2026-11-02T12:00:00Z')
  assert.equal(agoText('2026-11-02T11:59:50Z', now), 'just now'); assert.equal(agoText('2026-11-02T11:58:00Z', now), '2 min ago')
  assert.equal(agoText('2026-11-02T09:00:00Z', now), '3 h ago'); assert.equal(agoText('2026-10-28T12:00:00Z', now), '5 days ago'); assert.equal(agoText('', now), ''); assert.equal(agoText('x', now), '')
})

test('run state line: active shows last request ago, finished shows the end time and how long it ran', () => {
  const now = Date.parse('2026-11-02T12:00:00Z')
  const run = { ended_at: '2026-11-02T11:58:00Z', duration_s: 3600 * 81 }
  assert.equal(activityLine(run, runActivity({ lastActivity: run.ended_at, now }), { ...fmt, now }), 'Active · last request 2 min ago')
  const old = { ended_at: '2026-10-31T04:12:00Z', duration_s: 3600 * 81 }
  assert.equal(activityLine(old, runActivity({ lastActivity: old.ended_at, now }), { ...fmt, now }), 'Finished · W(2026-10-31) · ran 81 h')
  assert.equal(activityLine({}, { state: 'finished' }, { ...fmt, now }), 'Finished')
  assert.match(FINISHED_RULE, /finished run cannot be paused/); assert.match(WHERE_DEBUG_LIVES, /one button in the Run header/)
})
