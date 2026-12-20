import test from 'node:test'
import assert from 'node:assert/strict'
import { TABS, agentRows, enforcePreview, modeOptions, narrowChoices, stateBadge, tabRows, usedByLabel, useReasonText } from './useListView.js'

const VIEW = {
  mode: 'observe', version: 3, deny_all: false, effective: ['mcp_server:github', 'tool:search'],
  kinds: {
    tool: { granted: [{ asset_id: 'asset_1', name: 'search', state: 'granted', seen: 4 }],
      available: [{ asset_id: 'asset_2', name: 'delete_repo' }] },
    mcp_server: { granted: [{ asset_id: 'asset_3', name: 'github', state: 'not_bound', seen: 0 }], available: [] },
    skill: { granted: [], available: [] },
  },
  agents: { researcher: { narrowed: true, keep: ['tool:search'], effective: ['tool:search'], deny_all: false },
    writer: { narrowed: false, keep: null, effective: ['mcp_server:github', 'tool:search'], deny_all: false } },
  enforce_preview: { would_deny_calls: 2, days: 7 },
  options: { modes: ['observe', 'enforce'], mode_help: { observe: 'Calls proceed unchanged.', enforce: 'Withheld.' } },
}

test('tabs are agents, tools, MCP servers and skills', () => {
  assert.deepEqual(TABS.map(t => t.label), ['Agents', 'Tools', 'MCP servers', 'Skills'])
})

test('mode options come only from the server set', () => {
  assert.deepEqual(modeOptions(VIEW.options).map(o => o.value), ['observe', 'enforce'])
  assert.equal(modeOptions(VIEW.options)[0].help, 'Calls proceed unchanged.')
  assert.deepEqual(modeOptions(null), [])
})

test('tab rows: granted first with seen counts, then available', () => {
  const rows = tabRows(VIEW, 'tool')
  assert.deepEqual(rows.map(r => [r.name, r.granted, r.seen_label]), [['search', true, 'seen 4 times'], ['delete_repo', false, '']])
  const mcp = tabRows(VIEW, 'mcp_server')[0]
  assert.equal(mcp.badge.status, 'warning')
  assert.match(mcp.badge.label, /not bound/)
  assert.deepEqual(tabRows(VIEW, 'skill'), [])
  assert.deepEqual(tabRows(null, 'tool'), [])
})

test('agent rows show narrowing from the server', () => {
  const rows = agentRows(VIEW)
  assert.deepEqual(rows.map(r => [r.agent, r.summary]), [['researcher', 'narrowed to 1'], ['writer', "the application's 2"]])
  assert.deepEqual(narrowChoices(VIEW), ['mcp_server:github', 'tool:search'])
})

test('enforce preview explains and counts', () => {
  assert.match(enforcePreview(VIEW, 'enforce').text, /2 calls would have been withheld/)
  assert.match(enforcePreview({ ...VIEW, deny_all: true }, 'enforce').text, /withholds every/)
  assert.match(enforcePreview(VIEW, 'observe').text, /unchanged/)
})

test('used-by labels and reasons; never call pseudonymised data anonymous', () => {
  assert.equal(usedByLabel({ asset_1: 2 }, 'asset_1'), 'used by 2 applications')
  assert.equal(usedByLabel({ asset_1: 1 }, 'asset_1'), 'used by 1 application')
  assert.equal(usedByLabel({}, 'asset_1'), '')
  assert.equal(useReasonText('agent_narrowed'), 'removed for this agent')
  assert.equal(stateBadge('granted').icon, '✓')
  const all = JSON.stringify([VIEW, TABS, Object.values(VIEW.options)].map(String)) + useReasonText('x')
  assert.doesNotMatch(all, /anonymous/i)
})

test('skills tab: observed use is the skills gate delivering the skill', () => {
  const view = { kinds: { skill: { granted: [{ asset_id: 'a1', name: 'summarise', state: 'granted', seen: 3 },
    { asset_id: 'a2', name: 'triage', state: 'granted', seen: 0 }], available: [] } } }
  assert.deepEqual(tabRows(view, 'skill').map(r => r.seen_label), ['delivered 3 times', 'not delivered yet'])
})

test('CapMesh-managed rows carry a provenance badge; others none', () => {
  const v = { kinds: { skill: { granted: [{ asset_id: 'cm_1', name: 'review', state: 'granted', seen: 0,
    capmesh: { state: 'suspended', version: '1.0.0', capmesh_name: 'acme/security/review' } }],
  available: [{ asset_id: 'asset_9', name: 'plain' }] }, tool: { granted: [], available: [] }, mcp_server: { granted: [], available: [] } } }
  const rows = tabRows(v, 'skill')
  assert.equal(rows[0].capmesh.suspended, true)
  assert.equal(rows[1].capmesh, null)
  assert.equal(useReasonText('capability_suspended'), 'suspended in CapMesh (denied in observe and enforce)')
})
