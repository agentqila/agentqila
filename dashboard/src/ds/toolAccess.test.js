import test from 'node:test'
import assert from 'node:assert/strict'
import { REASONS, accessRows, countOutcome, decisionOutcome, policyLine, reasonText, registrationFor,
  toolKeyValid } from './toolAccess.js'

// Every code of slice 2 spec 5.2 (with slice 1's ws_decide reasons), 5.4 and 6.3.
const CODES = ['invalid_tool', 'unregistered', 'no_principal', 'unknown_workspace', 'not_member', 'workspace_archived',
  'unknown_scope', 'not_bound', 'no_grant', 'browse_only', 'insufficient', 'capped', 'invalid_chain', 'gate_error',
  'tool_not_permitted', 'invalid_tools', 'tool_policy_unavailable']

test('reasonText: every code in words, an unknown code as it is', () => {
  for (const c of CODES) {
    const t = reasonText(c)
    assert.ok(Object.hasOwn(REASONS, c), c)
    assert.notEqual(t, c, c)
    assert.ok(t.length > 0, c)
  }
  assert.equal(reasonText('no_grant'), 'no grant')
  assert.equal(reasonText('not_bound'), 'catalog not bound to the workspace')
  assert.equal(reasonText('some_future_code'), 'some_future_code')
  assert.equal(reasonText(''), 'unknown reason')
  assert.equal(reasonText(null), 'unknown reason')
  assert.equal(reasonText('toString'), 'toString', 'no prototype lookups')
})

test('toolKeyValid: the 4.1 name rules per kind', () => {
  for (const n of ['refund_payment', 'Bash', 'web_search', 'ns.tool:v1', 'a-b', 'x', 'a'.repeat(128),
    'mcp__github__create_issue']) {
    assert.equal(toolKeyValid(n, 'tool'), true, n)
  }
  for (const n of ['', 'a'.repeat(129), 'has space', 'slash/no', 'é', 'tab\t', null, undefined, 42]) {
    assert.equal(toolKeyValid(n, 'tool'), false, String(n))
  }
  for (const n of ['github', 'my-server_2', 'a'.repeat(64)]) assert.equal(toolKeyValid(n, 'mcp_server'), true, n)
  for (const n of ['', 'a'.repeat(65), 'dotted.name', 'colon:name', 'sp ace']) {
    assert.equal(toolKeyValid(n, 'mcp_server'), false, n)
  }
  assert.equal(toolKeyValid('refund_payment', 'skill'), false, 'unknown kind')
  assert.equal(toolKeyValid('refund_payment'), false, 'no kind')
})

// The one shape of GET /api/w/{ws}/tools (tool_access_api.py).
const row = (asset_id, kind, name, verdict, extra = {}) => ({ asset_id, kind, name, catalog_id: 'cat_f',
  catalog_name: 'Finance', namespace_id: 'ns_p', namespace_name: 'Payments', verdict, chain_failed: null, ...extra })

test('accessRows: verdicts as badges, in the server order, location as catalog › schema', () => {
  const rows = accessRows({
    tools: [
      row('asset_1', 'tool', 'refund_payment', 'no_grant', { chain_failed: 1 }),
      row('asset_2', 'mcp_server', 'github', 'allowed', { catalog_name: 'Eng', namespace_name: 'Repos' }),
      row('asset_3', 'tool', 'wire', 'not_bound'),
    ],
    policy: { unregistered_tools: 'allow' },
    policy_version: 7,
  })
  assert.deepEqual(rows.map(r => [r.name, r.status, r.label]), [
    ['refund_payment', 'withheld', 'withheld — no grant'],
    ['github', 'allowed', 'allowed'],
    ['wire', 'withheld', 'withheld — catalog not bound to the workspace'],
  ])
  assert.deepEqual(rows.map(r => r.location), ['Finance › Payments', 'Eng › Repos', 'Finance › Payments'])
  assert.deepEqual(rows.map(r => r.kind), ['tool', 'mcp_server', 'tool'])
  assert.deepEqual(rows.map(r => r.reason), ['no_grant', null, 'not_bound'])
  assert.deepEqual(rows.map(r => r.chain_failed), [1, null, null])
  assert.deepEqual(rows.map(r => r.key), ['asset_1', 'asset_2', 'asset_3'])
})

test('accessRows fails closed: only verdict "allowed" is allowed', () => {
  const rows = accessRows({ tools: [
    { name: 'a' }, { name: 'b', allowed: true }, { name: 'c', verdict: 'Allowed' }, { name: 'd', verdict: null },
    { name: 'e', verdict: 'allowed' }, null, 'junk', { name: 'f', verdict: 'engine_error' },
  ] })
  assert.deepEqual(rows.map(r => [r.name, r.status]), [['a', 'withheld'], ['b', 'withheld'], ['c', 'withheld'],
    ['d', 'withheld'], ['e', 'allowed'], ['f', 'withheld']])
  assert.equal(rows[0].label, 'withheld — unknown reason')
  assert.equal(rows[2].label, 'withheld — Allowed', 'an unknown code is shown as it is')
  assert.equal(new Set(rows.map(r => r.key)).size, rows.length)
})

test('accessRows: anything but {tools: [...]} gives no rows; at most 1,000 rows', () => {
  for (const a of [null, undefined, {}, { tools: 'x' }, 42, 'x', [row('asset_1', 'tool', 't', 'allowed')]]) {
    assert.deepEqual(accessRows(a), [])
  }
  const many = Array.from({ length: 1200 }, (_, i) => row(`asset_${i}`, 'tool', `t${i}`, 'allowed'))
  assert.equal(accessRows({ tools: many }).length, 1000)
})

test('policyLine: the org policy with its consequence', () => {
  assert.match(policyLine({ unregistered_tools: 'allow' }), /^Unregistered tools are allowed/)
  assert.match(policyLine({ unregistered_tools: 'withhold' }), /^Unregistered tools are withheld/)
  assert.match(policyLine({ tools: [], policy: { unregistered_tools: 'withhold' } }), /^Unregistered tools are withheld/)
  assert.match(policyLine('allow'), /^Unregistered tools are allowed/)
  for (const p of [null, undefined, {}, 'deny', { unregistered_tools: 'x' }]) {
    assert.equal(policyLine(p), 'Tool policy unknown.')
  }
})

test('registrationFor: an MCP tool registers its server, any other key the tool', () => {
  assert.deepEqual(registrationFor('mcp__github__create_issue'), { kind: 'mcp_server', name: 'github' })
  assert.deepEqual(registrationFor('mcp__my_srv-2__x'), { kind: 'mcp_server', name: 'my_srv-2' })
  assert.deepEqual(registrationFor('mcp__a__b__c'), { kind: 'mcp_server', name: 'a' }, 'first split')
  assert.deepEqual(registrationFor('refund_payment'), { kind: 'tool', name: 'refund_payment' })
  assert.deepEqual(registrationFor('mcp__github__'), { kind: 'tool', name: 'mcp__github__' }, 'no tool part')
  assert.deepEqual(registrationFor(null), { kind: 'tool', name: '' })
})

// C3 R4 Task 6 stores the A2A gate's reply findings as phase a2a_call, outcome withheld, the detail in the reason
// (a2a_gateway.Gateway._record): a redacted finding reads "redacted", a warned one "warned", never "withheld".
test('decisionOutcome: A2A reply findings are labelled redacted or warned, never withheld', () => {
  const row = (reason, extra = {}) => ({ phase: 'a2a_call', tool: 'a2a__planner', outcome: 'withheld', reason, ...extra })
  assert.equal(decisionOutcome(row('secret_redacted')), 'redacted')
  assert.equal(decisionOutcome(row('moderation_redacted')), 'redacted')
  assert.equal(decisionOutcome(row('secret_warned')), 'warned')
  assert.equal(decisionOutcome(row('moderation_warned')), 'warned')
  // a real withholding and a refusal keep their outcome
  assert.equal(decisionOutcome(row('secret_withheld')), 'withheld')
  assert.equal(decisionOutcome(row('moderation_withheld')), 'withheld')
  assert.equal(decisionOutcome(row('guardrail_withheld')), 'withheld')
  assert.equal(decisionOutcome(row('secret_blocked', { outcome: 'refused' })), 'refused')
  assert.equal(decisionOutcome(row('no_grant', { outcome: 'refused' })), 'refused')
  // only the A2A phase is relabelled: another phase's withheld row stays withheld whatever its reason
  for (const phase of ['request', 'reply', 'mcp_list', 'mcp_call', 'a2a_card']) {
    assert.equal(decisionOutcome(row('secret_redacted', { phase })), 'withheld', phase)
  }
  assert.equal(decisionOutcome(row(null)), 'withheld')
  assert.equal(decisionOutcome(null), '')
  assert.equal(decisionOutcome({}), '')
  for (const r of ['secret_redacted', 'secret_warned', 'moderation_redacted', 'secret_withheld', 'agent_pending']) {
    assert.ok(Object.hasOwn(REASONS, r), r)
  }
})

test('countOutcome: an A2A agent\'s withheld count says it holds redacted and warned findings too', () => {
  assert.equal(countOutcome({ tool: 'a2a__planner', outcome: 'withheld' }), 'withheld, redacted or warned')
  assert.equal(countOutcome({ tool: 'a2a__planner', outcome: 'refused' }), 'refused')
  assert.equal(countOutcome({ tool: 'a2a__planner', outcome: 'allowed' }), 'allowed')
  assert.equal(countOutcome({ tool: 'mcp__github__x', outcome: 'withheld' }), 'withheld')
  assert.equal(countOutcome({ tool: 'search', outcome: 'withheld' }), 'withheld')
  assert.equal(countOutcome(null), '')
})
