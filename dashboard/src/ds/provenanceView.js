// Provenance (where an agent / skill / tool / MCP server came from and what rules governed it): pure helpers.
// A run records its agent name, client, origin and models, and the guard rules that fired. It does NOT record an agent
// version, a policy bundle, the rules revision in force, a signature or the tool access at the time: those items carry
// a capture id (ds/capture/pages.js) and the screen shows 'No data available'.
import { num, arr } from '../runsShared.js'

const ORIGIN_WORDS = {
  user_prompt: 'Human prompt', agent_message: 'Agent message', continued: 'Continued session', notification: 'System notification',
  command_output: 'Command output', hook: 'Hook output', nudge: 'Automated nudge', unknown: '',
  human: 'Human prompt', subagent: 'Subagent', script: 'Script or SDK', legacy: 'Recorded before classification',
}

/** Items of a run's provenance. Each: {key, label, value: string|null, id: capture id when value is null, note}.
 *  detail = GET /api/runs/{id}, guard = GET /api/runs/{id}/guard, warnings = GET /api/runs/{id}/warnings (any may be null). */
export function runProvenance(detail, guard, warnings) {
  const run = (detail && detail.run) || null
  const name = run && (run.agent_name || '')
  const models = run ? arr(run.total_models_used).map((m) => String(m.model || '?').replace('claude-', '')) : []
  const fired = arr(warnings && warnings.guard)
  const limits = arr(guard && guard.limits)
  const origin = run ? (ORIGIN_WORDS[run.origin] || '') : ''
  return [
    { key: 'agent', label: 'Agent', value: run ? (name || (run.client === 'legacy' ? 'recorded before classification' : run.client) || '') || null : null, id: 'prov-agent', note: run ? `${run.client && run.client !== 'legacy' ? `client ${run.client}` : 'client not recorded'}${run.agent_type ? `, type ${run.agent_type}` : ''}` : '' },
    { key: 'agent_version', label: 'Agent version', value: null, id: 'prov-agent-version', note: '' },
    { key: 'models', label: 'Models called', value: models.length ? models.join(', ') : null, id: 'prov-models', note: '' },
    { key: 'origin', label: 'Run origin', value: origin || null, id: 'prov-origin', note: run && run.origin_sender ? `sender ${run.origin_sender}` : '' },
    { key: 'policy_bundle', label: 'Policy bundle', value: null, id: 'prov-policy-bundle', note: '' },
    { key: 'rules_revision', label: 'Rules revision', value: null, id: 'prov-rules-revision', note: '' },
    { key: 'rules_fired', label: 'Guard rules that fired in this run', value: guard || warnings ? (fired.length ? fired.map((g) => `${g.rule_id} v${g.rule_version} (${g.action} x${g.count})`).join('; ') : 'none fired') : null, id: 'prov-rules-fired', note: '' },
    { key: 'limits', label: 'Guard limits on the session now', value: limits.length ? limits.map((l) => `${l.label || l.scope}: ${l.enabled === false ? 'off' : `warn ${l.warn}, block ${l.block}`}`).join('; ') : null, id: 'prov-limits', note: 'current settings, not the settings at the time of the run' },
    { key: 'tool_access', label: 'Tool access at the time', value: null, id: 'prov-tool-access', note: '' },
    { key: 'signature', label: 'Signature', value: null, id: 'prov-signature', note: '' },
  ]
}

/** The one-line header: items in wireframe order. -> [{key, label, value|null, id}] */
export function headerItems(items) {
  const pick = (k) => items.find((i) => i.key === k)
  return ['agent', 'agent_version', 'policy_bundle', 'rules_revision', 'signature'].map(pick).filter(Boolean)
}

/** The 'Rules in force for a run' rows (the wireframe's five). */
export function inForceRows(items) {
  const pick = (k) => items.find((i) => i.key === k)
  return ['agent', 'agent_version', 'policy_bundle', 'rules_revision', 'tool_access'].map(pick).filter(Boolean)
}

/** Facts tiles of an asset from GET /api/catalog/assets/{id} (data = {asset, mirror, ...}).
 *  Created by / Origin are derived from the asset record; Signature / Approval are not recorded. */
export function assetFacts(data) {
  const a = (data && data.asset) || {}
  const mirror = data && data.mirror ? data.mirror : null
  const when = a.created_at ? String(a.created_at).slice(0, 10) : ''
  return [
    { key: 'created_by', label: 'Created by', value: a.created_by || null, sub: when ? `Registered ${when}` : '', id: 'prov-asset-created-by' },
    { key: 'origin', label: 'Origin', value: mirror ? 'Mirrored' : a.id ? 'Managed' : null,
      sub: mirror ? `Mirrored from ${mirror.source_full_name || 'an external registry'}` : 'Registered here. Other values: Mirrored (copied from a registry), External (not vetted; not recorded)', id: 'prov-asset-origin' },
    { key: 'signature', label: 'Signature', value: null, sub: '', id: 'prov-asset-signature' },
    { key: 'approval', label: 'Approval', value: null, sub: '', id: 'prov-asset-approval' },
  ]
}

/** Actions of the asset Provenance section with their availability. reason '' = available.
 *  Every one needs an endpoint that does not exist; the privilege each needs is named. */
export function assetActions({ role }) {
  const admin = role === 'admin'
  const priv = admin ? '' : ' Also needs the manage privilege on the namespace (admin).'
  return [
    { id: 'pin', label: 'Pin version', tone: 'primary', confirm: false, reason: `there are no asset versions or pins yet (an asset has one record).${priv}` },
    { id: 'review', label: 'Review changes', tone: 'plain', confirm: false, reason: 'there is no version history to compare' },
    { id: 'approve', label: 'Request approval', tone: 'plain', confirm: false, reason: `approvals are not built.${priv}` },
    { id: 'revoke', label: 'Revoke', tone: 'danger', confirm: true, reason: `revoking an asset for the agents using it is not built (grants are revoked on the namespace Permissions tab).${priv}` },
  ]
}

/** Run picker options from GET /api/runs: newest first, at most `n`. -> [{id, label}] */
export function runOptions(list, n = 20) {
  return arr(list).slice(0, n).map((r) => ({ id: String(r.run_id || ''), label: `${String(r.title || r.agent_name || 'run').slice(0, 48)} (${String(r.started_at || '').slice(0, 10)})` })).filter((o) => o.id)
}

export const countText = (n, one, many) => `${num(n)} ${num(n) === 1 ? one : many}`
