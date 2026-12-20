// Split by client: the pure helpers behind the wizard card and the Client routing panel.
import test from 'node:test'
import assert from 'node:assert/strict'
import { routeRows, routeOptions, sinceWords, cardState, planLines, tableRows, EMBEDDED_NOTE, HISTORY_STAYS_WORDS, ROUTE_ONLY_LABEL, mergeManifest } from './splitByClient.js'

const state = {
  client_profiles: ['claude_code', 'codex'],
  mappings: [{ client_profile: 'codex', workspace_id: 'ws_cx', updated_by: 'admin', updated_at: '2026-11-23T10:05:00+00:00' }, { client_profile: 'old_tool', workspace_id: 'ws_x', updated_by: 'a', updated_at: null }],
  workspaces: [{ id: 'ws_default', name: 'Default' }, { id: 'ws_cx', name: 'Codex' }],
}

test('one row per client, a mapping for an unlisted profile stays visible, embedded is fixed', () => {
  const rows = routeRows(state)
  assert.deepEqual(rows.map(r => r.client), ['claude_code', 'codex', 'old_tool', 'embedded'])
  assert.equal(rows[0].workspace_id, '')
  assert.equal(rows[1].workspace_id, 'ws_cx')
  assert.equal(rows[3].fixed, true)
  assert.equal(routeRows(null).length, 1, 'no answer yet: only the fixed row')
})

test('the select offers no-rule first and never the default workspace twice', () => {
  const o = routeOptions(state)
  assert.deepEqual(o.map(x => x.value), ['', 'ws_cx'])
  assert.match(o[0].label, /no rule/)
})

test('the since words say when the rule took effect, or that there is none', () => {
  const rows = routeRows(state)
  assert.match(sinceWords(rows[0]), /^No rule/)
  assert.match(sinceWords(rows[1]), /Rule in effect since .*2026.*set by admin.*new runs only/)
  assert.equal(sinceWords(rows[2]), 'Rule in effect.')
  assert.equal(sinceWords(rows[3]), EMBEDDED_NOTE)
})

const plan = { ok: true, noop: false, create: [{ name: 'Codex' }], moves: [{ name: 'Codex', runs: 1 }, { name: 'Claude Code', runs: 4 }],
  left_in_source: [{ client: 'cursor', runs: 2 }], routes: [{ client_profile: 'codex', target_name: 'Codex' }],
  totals: { runs: 5, tables: { cc_run_workspaces: 5, cc_run_agents: 2 } } }

test('card state: loading, error, refused with the server reason, nothing to do, plan', () => {
  assert.equal(cardState(null).kind, 'loading')
  assert.equal(cardState({ loading: true }).kind, 'loading')
  assert.deepEqual(cardState({ error: 'HTTP 500' }), { kind: 'error', words: 'HTTP 500' })
  const r = cardState({ plan: { ok: false, refused: { code: 'privacy_mode', reason: 'Default is in aggregate_only.' } } })
  assert.deepEqual([r.kind, r.words, r.code, r.canRouteOnly], ['refused', HISTORY_STAYS_WORDS, 'privacy_mode', true])
  assert.equal(r.detail, 'Default is in aggregate_only.')
  assert.equal(cardState({ plan: { ok: false, refused: { code: 'source_archived', reason: 'archived' } } }).canRouteOnly, undefined)
  assert.equal(cardState({ plan: { ok: true, noop: true } }).kind, 'noop')
  assert.equal(cardState({ plan }).kind, 'plan')
})

test('plan lines and table rows are words and numbers from the server plan', () => {
  const l = planLines(plan)
  assert.equal(l[0], 'Create the workspace Codex.')
  assert.match(l[1], /Move 1 run to Codex/)
  assert.match(l[2], /Move 4 runs to Claude Code/)
  assert.match(l[3], /2 runs from cursor stay/)
  assert.match(l[4], /New codex runs will land in Codex/)
  assert.deepEqual(tableRows(plan), [{ table: 'cc_run_agents', rows: 2 }, { table: 'cc_run_workspaces', rows: 5 }])
  assert.deepEqual(planLines({ ok: false }), [])
})

const routeOnlyPlan = { ok: true, move_history: false, source_name: 'Default', create: [{ name: 'Codex' }], privacy_inherit: { telemetry_mode: 'pseudonymised_controlled', content_mode: 'encrypted' },
  history_stays: { runs: 19, source_name: 'Default' }, routes: [{ client_profile: 'codex', target_name: 'Codex', action: 'write_later', wait_s: 30 }, { client_profile: 'claude_code', target_name: 'Claude Code', action: 'keep' }] }

test('route-only plan: words, card state and the button label', () => {
  assert.equal(ROUTE_ONLY_LABEL, 'Create the workspaces and route new traffic only')
  assert.equal(HISTORY_STAYS_WORDS, 'History stays in Default because its privacy mode ties identifiers to the workspace.')
  const s = cardState({ plan: routeOnlyPlan })
  assert.deepEqual([s.kind, s.routeOnly], ['plan', true])
  assert.equal(cardState({ plan: { ...routeOnlyPlan, noop: true } }).kind, 'noop')
  // a refusal of the route-only plan itself is shown as the server says it, with no second offer
  const r = cardState({ plan: { ok: false, move_history: false, refused: { code: 'privacy_mode', reason: 'x' } } })
  assert.deepEqual([r.words, r.canRouteOnly], ['x', undefined])
  const l = planLines(routeOnlyPlan)
  assert.match(l[0], /Create the workspace Codex, with the same members and privacy as Default/)
  assert.match(l[1], /pseudonymised_controlled mode, content encrypted.*own pseudonym key/)
  assert.match(l[2], /History stays in Default: 19 runs are not moved or changed/)
  assert.match(l[3], /codex runs will land in Codex, switched on about 30 seconds/)
  assert.match(l[4], /claude_code runs keep their existing rule/)
})

test('manifests of the two passes merge into one undo manifest', () => {
  const a = { source: 'ws_default', move_history: false, created: [{ workspace_id: 'w1' }], routes: [] }
  const b = { source: 'ws_default', move_history: false, created: [], routes: [{ client_profile: 'codex', workspace_id: 'w1' }] }
  const m = mergeManifest(a, b)
  assert.equal(m.created.length, 1)
  assert.deepEqual(m.routes, b.routes)
  assert.deepEqual(mergeManifest(m, b).routes, b.routes)
  assert.equal(mergeManifest(null, b), b)
  assert.equal(mergeManifest({ ...a, move_history: true }, b), b)
})
