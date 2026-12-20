// Pending agent proposals (autowire enrolment): an agent ID a process reported that its application does not list yet.
// GET /api/w/{ws}/agent-proposals -> {proposals: [{agent, application_id?, application_name?, framework, sdk_version, state,
// seen_count, first_seen, last_seen}]}. Nothing connects under the ID until a workspace administrator approves it. The server's key
// names live in agentProposalRow only: if the backend renames one, change that one line.

export const STAGE_LABEL = 'Awaiting approval'
export const STAGE_NEXT = 'A workspace administrator approves this agent ID (Agents > Pending agents); it connects after that.'
export const APPROVE_AGENT_EXPLAIN = 'Approving adds this agent ID to the application so it can connect and appear in the Agents list. It does not grant access to any tool, server or skill: the use list still decides that.'
export const DISMISS_AGENT_EXPLAIN = 'Dismissing hides this proposal. Nothing is registered, and the agent is not blocked from being reported again.'

/** One server proposal as the view reads it (the single place the server's key names are mapped). */
export function agentProposalRow(p) {
  const x = p || {}
  return { agent: x.agent ?? x.agent_id ?? '', application_id: x.application_id ?? '', application_name: x.application_name ?? x.application ?? '',
    framework: x.framework ?? '', sdk_version: x.sdk_version ?? '', state: x.state ?? '',
    seen_count: Number.isFinite(x.seen_count) ? x.seen_count : 0, first_seen: x.first_seen ?? null, last_seen: x.last_seen ?? null }
}

/** The pending proposals only, normalised, newest contact first. */
export const pendingAgentProposals = list => (Array.isArray(list) ? list : []).map(agentProposalRow)
  .filter(p => p.state === 'pending' && p.agent).sort((a, b) => String(b.last_seen || '').localeCompare(String(a.last_seen || '')))

const keyOf = (application, agent) => `${application || ''}/${agent || ''}`

/** The set of "application/agent" keys with a pending proposal (an agent row with the same key reads "Awaiting approval"). */
export const awaitingApproval = list => new Set(pendingAgentProposals(list).map(p => keyOf(p.application_id, p.agent)))

/** The Onboarding cell of an agent row: the service's own stage, unless a proposal for this agent is waiting for approval. */
export function stageOf(row, awaiting) {
  const r = row || {}
  if (awaiting && r.agent_id && awaiting.has(keyOf(r.application_id, r.agent_id))) return { label: STAGE_LABEL, next_step: 'awaiting_approval' }
  return r.onboarding || null
}


/** Table rows for pending agents the status list does not carry yet (an ID no application lists has no status row), so an
 *  agent that only has a proposal still appears in the Agents table, as "Awaiting approval". Rows are marked `proposal: true`. */
export function proposalOnlyRows(proposals, statusRows, environmentOf = () => '') {
  const have = new Set((Array.isArray(statusRows) ? statusRows : []).map(r => keyOf(r.application_id, r.agent_id)))
  return pendingAgentProposals(proposals).filter(p => !have.has(keyOf(p.application_id, p.agent)))
    .map(p => ({ proposal: true, application_id: p.application_id, agent_id: p.agent, application_name: p.application_name || p.application_id,
      environment: environmentOf(p.application_id) || 'unknown', integration_mode: 'embedded', registered: true, application_status: 'active',
      connection: 'unknown', last_seen: p.last_seen, instance_count: 0, sdk_version: p.sdk_version, instances: [], instances_truncated: false,
      connected_instances: 0, current_instances: 0, expected_config_version: '-', expected_workspace_config_version: '-', evaluation: {},
      policy_inheritance: null, latest_application_run_id: null, onboarding: null }))
}
