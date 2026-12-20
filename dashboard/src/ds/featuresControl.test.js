// The pure helpers of the Admin Features page: pillar grouping, state chips, why a switch is locked, what the preview dialog
// shows (blocked / confirm / request / noop), request buttons, the words after a switch. The server decides; these only word it.
import test from 'node:test'
import assert from 'node:assert/strict'
import { canSwitch, chipOf, desiredOf, lockedWhy, outcomeOf, pillarGroups, planView, requestActions, requestLine, scopeChoices, scopeQuery, overrideOptions, filterByOverride, setAtText, overridableChip, overrideCount, staleCount, overrideLines, sourceLine } from './featuresControl.js'

const row = (over = {}) => ({ id: 'incident_detector', name: 'Incident detector', category: 'Observability', risky: false, requires: [], pending: null, why: '',
  state: { id: 'incident_detector', enabled: false, reason: 'flag_off' }, control: { kind: 'registry', scopes: ['instance'], locked: false, locked_by: null, kill: true }, ...over })

test('pillars keep the server order and every row lands in one group', () => {
  const g = pillarGroups({ pillars: ['Compression', 'Observability'], rows: [row(), row({ id: 'a', category: 'Compression' }), row({ id: 'b', category: 'Extra' })] })
  assert.deepEqual(g.map(x => [x.name, x.rows.length]), [['Compression', 1], ['Observability', 1], ['Extra', 1]])
  assert.deepEqual(pillarGroups(null), [])
  assert.deepEqual(pillarGroups({ pillars: ['Empty'], rows: [] }), [])
})

test('scopes: a local install has one, a shared one has four', () => {
  assert.deepEqual(scopeChoices({ shared: false }), ['instance'])
  assert.deepEqual(scopeChoices({ shared: true }), ['instance', 'org', 'department', 'workspace'])
  assert.equal(scopeQuery('department', '', '', 'd 1'), '?department_id=d%201')
  assert.deepEqual(scopeChoices(null), ['instance'])
  assert.equal(scopeQuery('workspace', '', 'ws a'), '?workspace_id=ws%20a')
  assert.equal(scopeQuery('instance', 'o', 'w'), '')
})

test('the state chip never guesses: on, off, killed, needs, not in edition, always on', () => {
  assert.deepEqual(chipOf(row({ state: { enabled: true, reason: '' } })), { text: 'On', tone: 'ok' })
  assert.deepEqual(chipOf(row()), { text: 'Off', tone: 'plain' })
  assert.deepEqual(chipOf(row({ state: { enabled: false, reason: 'killed' } })), { text: 'Killed', tone: 'bad' })
  assert.deepEqual(chipOf(row({ state: { enabled: false, reason: 'needs:local_workspaces' } })), { text: 'Needs local workspaces', tone: 'warn' })
  assert.equal(chipOf(row({ state: { enabled: false, reason: 'not_in_edition' } })).text, 'Not in your edition')
  assert.equal(chipOf(row({ state: { enabled: false, reason: 'disabled_by_scope' } })).text, 'Off for this scope')
  assert.equal(chipOf(row({ control: { kind: 'fixed', scopes: [] }, state: { enabled: true } })).text, 'Always on')
})

test('why a switch cannot be used: core, owned elsewhere, level, environment lock, waiting request; else it can', () => {
  assert.match(lockedWhy(row({ control: { kind: 'fixed', scopes: [] } }), 'instance'), /always on/)
  assert.match(lockedWhy(row({ control: { kind: 'linked', scopes: [] } }), 'instance'), /own page/)
  assert.match(lockedWhy(row(), 'org'), /Not available at this level/)
  assert.match(lockedWhy(row({ control: { kind: 'registry', scopes: ['instance'], locked: true, locked_by: 'CC_ANOMALY' } }), 'instance'), /CC_ANOMALY/)
  assert.match(lockedWhy(row({ pending: { request_id: 'fs_1' } }), 'instance'), /waiting for approval/)
  assert.equal(lockedWhy(row(), 'instance'), '')
  assert.equal(canSwitch(row(), 'instance'), true)
  assert.equal(canSwitch(row({ control: { kind: 'fixed', scopes: [] } }), 'instance'), false)
})

test('a click asks for the opposite of the state', () => {
  assert.equal(desiredOf(row()), 'on')
  assert.equal(desiredOf(row({ state: { enabled: true } })), 'off')
})

test('the preview: cascade and stops are listed, risky asks for approval on a shared install, a block disables confirm', () => {
  const base = { id: 'workspace_token_enforcement', name: 'Workspace token enforcement', desired: 'on', ok: true, noop: false, kill: false, needs_approval: true,
    cascades: [{ id: 'local_workspaces', name: 'Workspaces in local mode', action: 'enable', reason: 'Workspace token enforcement needs Workspaces in local mode.' }],
    consequences: [{ id: 'workspace_token_enforcement', name: 'Workspace token enforcement', on: 'Requests need a token.', cost: 'Untokened calls are refused.' }],
    blocks: [], effect: { on: 'Requests without a token are refused.', off: 'Requests are attributed.', cost: 'None.' } }
  const local = planView(base, { shared: false })
  assert.equal(local.mode, 'confirm')
  assert.equal(local.confirmLabel, 'Turn on')
  assert.match(local.lines.enables[0], /Also turns on Workspaces in local mode/)
  assert.match(local.lines.risky[0], /Cost: Untokened calls are refused/)
  assert.equal(local.lines.effect, 'Requests without a token are refused.')
  const shared = planView(base, { shared: true })
  assert.equal(shared.mode, 'request')
  assert.equal(shared.confirmLabel, 'Send for approval')
  assert.match(shared.title, /Ask for approval/)
  const off = planView({ ...base, desired: 'off', needs_approval: false, consequences: [], cascades: [{ id: 'x', name: 'Judges', action: 'stops', reason: 'Judges need Evaluation.' }] }, { shared: true })
  assert.equal(off.mode, 'confirm')
  assert.equal(off.danger, true)
  assert.match(off.lines.stops[0], /Stops working: Judges/)
  assert.equal(off.lines.effect, 'Requests are attributed.')
  const blocked = planView({ ...base, ok: false, blocks: [{ code: 'env_locked', id: 'x', message: 'CC_LOCAL_WORKSPACES is set by an environment variable.' }], cascades: [] })
  assert.equal(blocked.mode, 'blocked')
  assert.match(blocked.lines.blocks[0], /environment variable/)
  assert.equal(planView({ ...base, noop: true }).mode, 'noop')
  const kill = planView({ ...base, desired: 'off', kill: true, needs_approval: false, consequences: [], cascades: [] })
  assert.deepEqual([kill.title, kill.confirmLabel, kill.danger], ['Kill Workspace token enforcement now?', 'Kill it now', true])
})

test('requests: who may press what, and the line', () => {
  const r = { request_id: 'fs_1', feature_id: 'judges_rules', scope_kind: 'system', scope_id: '', desired: 'on', kill: false, state: 'pending', requested_by: 'ana', requested_at: '2026-11-22T10:00:00Z' }
  assert.deepEqual(requestActions(r, 'bob', false), ['approve', 'reject'])
  assert.deepEqual(requestActions(r, 'ana', false), ['cancel'])
  assert.deepEqual(requestActions(r, 'ana', true), ['approve', 'cancel'])
  assert.deepEqual(requestActions({ ...r, state: 'applied' }, 'bob', false), [])
  assert.equal(requestLine(r, { judges_rules: 'Judges' }), 'Judges: turn on (this install), asked by ana on 2026-11-22')
  assert.match(requestLine({ ...r, scope_kind: 'org', scope_id: 'org_default' }), /org org_default/)
})

test('the words after a switch: applied, waiting, blocked, self-approval, refused', () => {
  assert.equal(outcomeOf(200, { applied: true }).tone, 'ok')
  assert.match(outcomeOf(200, { noop: true }).text, /already/)
  assert.match(outcomeOf(202, { pending: true }).text, /second administrator/)
  assert.match(outcomeOf(409, { error: 'blocked', plan: { blocks: [{ message: 'It is locked.' }] } }).text, /It is locked/)
  assert.match(outcomeOf(403, { error: 'self_approval' }).text, /cannot approve/)
  assert.match(outcomeOf(503, { error: 'the change could not be audit-logged, so it was not applied' }).text, /audit-logged/)
  assert.match(outcomeOf(500, null).text, /HTTP 500/)
})

test('overrides: the chips, the filter, the locked reasons and where a state comes from', () => {
  const OPTS = [{ value: 'none', label: 'Not allowed' }, { value: 'department', label: 'Departments' }, { value: 'workspace', label: 'Departments and workspaces' }]
  const rows = [row({ id: 'a', set_at: 'install', override_at: 'none' }), row({ id: 'b', set_at: 'organization', override_at: 'department' }), row({ id: 'c', set_at: 'organization', override_at: 'workspace' })]
  assert.deepEqual(overrideOptions({ override_options: OPTS }).map(o => o.value), ['none', 'department', 'workspace'])
  assert.deepEqual(overrideOptions(null), [])
  assert.deepEqual(filterByOverride(rows, 'department').map(r => r.id), ['b'])
  assert.deepEqual(filterByOverride(rows, 'none').map(r => r.id), ['a'])
  assert.equal(filterByOverride(rows, '').length, 3)
  assert.deepEqual(pillarGroups({ pillars: ['Observability'], rows }, 'workspace')[0].rows.map(r => r.id), ['c'])
  assert.equal(setAtText(rows[0]), 'Install')
  assert.equal(setAtText(rows[1]), 'Organization')
  assert.equal(overridableChip(rows[0], OPTS), null)
  assert.equal(overridableChip(row({ set_at: 'organization', override_at: 'none' }), OPTS), null)
  assert.equal(overridableChip(rows[2], OPTS), 'Overridable: Departments and workspaces')
  // locked reasons
  assert.match(lockedWhy(row({ set_at: 'install' }), 'org'), /install level/)
  const org = { kind: 'registry', scopes: ['instance', 'org'] }
  assert.equal(lockedWhy(row({ set_at: 'organization', control: org }), 'workspace'), 'Set by the organization; overriding is not allowed.')
  assert.equal(lockedWhy(row({ set_at: 'organization', override_at: 'department', control: { kind: 'registry', scopes: ['instance', 'org', 'department'] } }), 'department'), '')
  assert.equal(lockedWhy(row({ set_at: 'organization', override_at: 'department', control: { kind: 'registry', scopes: ['instance', 'org', 'department'] } }), 'workspace'), 'Set by the organization; overriding is not allowed.')
  // counts, lines, source
  const withOv = row({ overrides: { active: [{ level: 'department', name: 'Support', scope_id: 'd1', by: 'ann', at: '2026-11-20T10:00:00Z' }], stale: [{ level: 'workspace', scope_id: 'w1' }] } })
  assert.deepEqual([overrideCount(withOv), staleCount(withOv)], [1, 1])
  assert.deepEqual(overrideLines(withOv), ['department Support: off, by ann on 2026-11-20'])
  assert.equal(sourceLine(row({ control: { kind: 'registry', narrowed_by: 'department' } }), 'workspace'), 'Off at the department level.')
  assert.equal(sourceLine(row({ state: { enabled: true } }), 'department'), 'On, as the organization has it.')
  assert.equal(sourceLine(row(), 'org'), '')
  assert.equal(scopeQuery('department', '', '', 'd 1'), '?department_id=d%201')
  // a delegation request reads as such
  assert.match(requestLine({ feature_id: 'override:judges_rules', scope_kind: 'org', scope_id: 'o', plan: { kind: 'override', override_at: 'department' }, requested_by: 'ana', requested_at: '2026-11-22T10:00:00Z' }, { judges_rules: 'Judges' }, OPTS), /Judges: allow overrides \(Departments\)/)
  assert.match(outcomeOf(200, { applied: true, cleared: 2 }).text, /Cleared 2 overrides/)
})
