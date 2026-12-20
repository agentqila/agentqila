import test from 'node:test'
import assert from 'node:assert/strict'
import { agentProposalRow, pendingAgentProposals, awaitingApproval, stageOf, STAGE_LABEL } from './agentProposals.js'

const raw = [
  { agent: 'writer', application_id: 'app1', application_name: 'Support', framework: 'langgraph', sdk_version: '0.3', state: 'pending', seen_count: 3, last_seen: '2026-12-02T10:00:00+00:00' },
  { agent: 'scout', application_id: 'app1', state: 'pending', seen_count: 1, last_seen: '2026-12-02T11:00:00+00:00' },
  { agent: 'old', application_id: 'app1', state: 'dismissed', seen_count: 9 },
  { agent: 'done', state: 'approved' },
]

test('agentProposalRow maps the server keys in one place and fills defaults', () => {
  assert.deepEqual(agentProposalRow({ agent_id: 'a', application: 'App' }), { agent: 'a', application_id: '', application_name: 'App', framework: '', sdk_version: '', state: '', seen_count: 0, first_seen: null, last_seen: null })
  assert.equal(agentProposalRow(null).agent, '')
})

test('only pending proposals are listed, newest contact first; junk input is an empty list', () => {
  assert.deepEqual(pendingAgentProposals(raw).map(p => p.agent), ['scout', 'writer'])
  assert.deepEqual(pendingAgentProposals(undefined), [])
  assert.deepEqual(pendingAgentProposals([{ state: 'pending' }]), [])  // no agent id, nothing to approve
})

test('an agent row with a pending proposal reads Awaiting approval; otherwise the service stage is kept', () => {
  const awaiting = awaitingApproval(raw)
  const onboarding = { stage: 'connected', label: 'Connected', next_step: null, evidence: { heartbeat: true, runs: 0, tool_events: 0, evaluations: 0 } }
  assert.equal(stageOf({ application_id: 'app1', agent_id: 'writer', onboarding }, awaiting).label, STAGE_LABEL)
  assert.equal(stageOf({ application_id: 'app2', agent_id: 'writer', onboarding }, awaiting), onboarding, 'same ID in another application is not waiting')
  assert.equal(stageOf({ application_id: 'app1', agent_id: 'old', onboarding }, awaiting), onboarding, 'a dismissed proposal does not change the stage')
  assert.equal(stageOf({ application_id: 'app1', agent_id: null, onboarding }, awaiting), onboarding)
  assert.equal(stageOf({ onboarding: null }, awaiting), null)
})

test('a pending agent with no status row gets a table row; one that already has a row does not', async () => {
  const { proposalOnlyRows } = await import('./agentProposals.js')
  const rows = proposalOnlyRows(raw, [{ application_id: 'app1', agent_id: 'writer' }], () => 'prod')
  assert.deepEqual(rows.map(r => r.agent_id), ['scout'])
  assert.equal(rows[0].proposal, true)
  assert.equal(rows[0].environment, 'prod')
  assert.deepEqual(proposalOnlyRows(undefined, undefined), [])
})
