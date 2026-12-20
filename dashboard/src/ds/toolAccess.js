// Tool access in words (slice 2 spec 7.2): the reason codes of the tool decision (5.2), the tool gate (5.4) and the
// proxy's refusals (6.3); the registration name rule (4.1); the Workspace Tools table rows; the org policy line.
// Pure, so node --test covers what the Tools pages show. Nothing here decides access: the verdicts come from the
// server, which asks cc-catalog's tool_filter.

import { MAX_ROWS } from './table.js'

// Every code a withheld or refused tool can carry, in a few words (lower case: shown after "withheld — ").
export const REASONS = {
  // 5.2: the tool decision.
  invalid_tool: 'invalid tool name',
  unregistered: 'not registered (policy withholds unregistered tools)',
  no_principal: 'no principal on the request',
  // 5.2 step 3: slice 1's ws_decide, for the first registration that failed.
  unknown_workspace: 'unknown workspace',
  not_member: 'not a member of the workspace',
  workspace_archived: 'workspace archived',
  unknown_scope: 'schema not in the catalog',
  not_bound: 'catalog not bound to the workspace',
  no_grant: 'no grant',
  browse_only: 'browse only, read needed',
  insufficient: 'grant too low, read needed',
  capped: 'capped by the workspace role or a read-only binding',
  invalid_chain: 'invalid delegation chain',
  // 5.4: the tool gate.
  gate_error: 'tool gate error (failed closed)',
  // 6.3: refusals of the whole request.
  tool_not_permitted: 'tool_choice names a tool that is not permitted',
  invalid_tools: 'malformed tools field',
  tool_policy_unavailable: 'tool policy unavailable (failed closed)',
  // C3 R4 A2A gateway: the gate's reply findings (phase a2a_call) and the access refusals of an agent call.
  secret_redacted: 'secret in the agent’s answer redacted',
  secret_warned: 'secret in the agent’s answer (warned)',
  secret_withheld: 'secret in the agent’s answer withheld',
  secret_blocked: 'secret in the message (blocked)',
  moderation_redacted: 'moderation: part of the answer redacted',
  moderation_warned: 'moderation: answer flagged (warned)',
  moderation_withheld: 'moderation: answer withheld',
  guardrail_withheld: 'guardrail: answer withheld',
  agent_pending: 'agent card not approved yet',
  agent_quarantined: 'agent quarantined: card changed',
  agent_disabled: 'agent disabled',
  depth_exceeded: 'delegation too deep',
  delegation_cycle: 'delegation cycle',
}

// The outcome a decision row is shown with. The A2A gateway stores its reply findings (C3 R4 Task 6) as phase
// `a2a_call` with outcome `withheld` and the detail in the reason: a `*_redacted` reason was redacted and a
// `*_warned` one only warned, and they are labelled so, never "withheld". Every other row shows its outcome.
export function decisionOutcome(row) {
  const r = row && typeof row === 'object' ? row : {}
  const outcome = typeof r.outcome === 'string' ? r.outcome : ''
  const reason = typeof r.reason === 'string' ? r.reason : ''
  if (r.phase === 'a2a_call' && outcome === 'withheld') {
    if (reason.endsWith('_redacted')) return 'redacted'
    if (reason.endsWith('_warned')) return 'warned'
  }
  return outcome
}

// The outcome a per-minute count is shown with. Counts carry no reason, so an A2A agent's `withheld` count (key
// `a2a__<agent>`) also holds its redacted and warned reply findings: it says so instead of claiming all were withheld.
export function countOutcome(count) {
  const c = count && typeof count === 'object' ? count : {}
  const outcome = typeof c.outcome === 'string' ? c.outcome : ''
  if (outcome === 'withheld' && typeof c.tool === 'string' && c.tool.startsWith('a2a__')) {
    return 'withheld, redacted or warned'
  }
  return outcome
}

// The code in words; an unknown code is shown as it is (never hidden), a missing one as "unknown reason".
export function reasonText(code) {
  if (typeof code !== 'string' || !code) return 'unknown reason'
  return Object.hasOwn(REASONS, code) ? REASONS[code] : code
}

// 4.1: a `tool` is named as the model sees it; an `mcp_server` as it appears in mcp__<server>__<tool>.
const NAME_RULES = {
  tool: /^[A-Za-z0-9_.:-]{1,128}$/,
  mcp_server: /^[A-Za-z0-9_-]{1,64}$/,
}

export function toolKeyValid(name, kind) {
  const rule = Object.hasOwn(NAME_RULES, kind) ? NAME_RULES[kind] : null
  return !!rule && typeof name === 'string' && rule.test(name)
}

// A tool key seen unregistered, as the registration that would govern it: `mcp__<server>__<tool>` registers its
// server (split at the first `__` after the prefix, as the server does), anything else the tool itself.
export function registrationFor(key) {
  const k = typeof key === 'string' ? key : ''
  const m = /^mcp__([A-Za-z0-9_-]{1,64}?)__./.exec(k)
  return m ? { kind: 'mcp_server', name: m[1] } : { kind: 'tool', name: k }
}

function str(v) {
  return typeof v === 'string' && v ? v : null
}

// GET /api/w/{ws}/tools answers `{tools: [{asset_id, kind, name, catalog_id, catalog_name, namespace_id,
// namespace_name, verdict: "allowed" | <reason code>, chain_failed}], policy, policy_version}` → DataTable rows, in the
// server's order, at most MAX_ROWS: {key, asset_id, name, kind, location ("catalog › schema"), status ("allowed" |
// "withheld", a StatusBadge status), reason, reason_text, label (the StatusBadge text), chain_failed}. Allowed only
// when the verdict is exactly "allowed"; any other verdict (or none) reads as withheld.
export function accessRows(apiAnswer) {
  const list = apiAnswer && Array.isArray(apiAnswer.tools) ? apiAnswer.tools : []
  return list.slice(0, MAX_ROWS).filter(t => t && typeof t === 'object').map((t, i) => {
    const allowed = t.verdict === 'allowed'
    const reason = allowed ? null : str(t.verdict)
    const words = allowed ? null : reasonText(reason)
    return {
      key: str(t.asset_id) || `${i}:${t.name}`,
      asset_id: str(t.asset_id),
      name: typeof t.name === 'string' ? t.name : '',
      kind: t.kind === 'mcp_server' ? 'mcp_server' : 'tool',
      location: [str(t.catalog_name), str(t.namespace_name)].filter(Boolean).join(' › '),
      status: allowed ? 'allowed' : 'withheld',
      reason,
      reason_text: words,
      label: allowed ? 'allowed' : `withheld — ${words}`,
      chain_failed: Number.isInteger(t.chain_failed) ? t.chain_failed : null,
    }
  })
}

// The org policy (`{unregistered_tools}`, an API answer carrying `policy`, or the value itself) in one line with
// its consequence. An unreadable policy says so rather than guessing.
export function policyLine(policy) {
  let v = policy
  if (v && typeof v === 'object' && v.policy !== undefined) v = v.policy
  if (v && typeof v === 'object') v = v.unregistered_tools
  if (v === 'allow') {
    return 'Unregistered tools are allowed: only registered tools are governed, and every other tool reaches the model.'
  }
  if (v === 'withhold') {
    return 'Unregistered tools are withheld: only registered tools a principal is granted reach the model.'
  }
  return 'Tool policy unknown.'
}
