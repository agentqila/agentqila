// Automatic workflow capture (plan 2026-11-11, slice 3): wording for the dashboard views. Decisions stay in Rust and
// the store; this file only turns their ids, counts, part names and fixed codes into sentences. No content.

export const REPRODUCTION_LABEL = 'reproduction, not exact replay'

/** Origin of a revision: `captured` (recorded by the proxy) or `supplied` (saved by a person). Older rows read as supplied. */
export function originText(v) {
  const o = v && v.origin === 'captured' ? 'captured' : 'supplied'
  return o === 'captured' ? `Captured by the proxy · ${REPRODUCTION_LABEL}` : 'Supplied by a person'
}

export function runCountText(n) {
  const c = Number.isInteger(n) && n > 0 ? n : 0
  return `${c} ${c === 1 ? 'run' : 'runs'} on this version`
}

const ROLE_ORDER = ['system', 'developer', 'user', 'assistant', 'tool', 'other']
const kb = n => { const b = Number.isFinite(n) && n > 0 ? n : 0; return b < 1024 ? `${b} B` : `${(b / 1024).toFixed(1)} KB` }

/** The last captured run's content-free counts on a version (messages by role, round trips, decoded body sizes).
 *  Empty string when the version has no counted run. */
export function runCountsText(c) {
  if (!c || typeof c !== 'object') return ''
  const n = Number.isInteger(c.message_count) ? c.message_count : 0
  const roles = ROLE_ORDER.filter(r => Number.isInteger(c.messages?.[r]) && c.messages[r] > 0).map(r => `${c.messages[r]} ${r}`)
  const t = Number.isInteger(c.turns) ? c.turns : 0
  return `Last run: ${n} ${n === 1 ? 'message' : 'messages'}${roles.length ? ` (${roles.join(', ')})` : ''}, ` +
    `${t} ${t === 1 ? 'turn' : 'turns'}, request ${kb(c.request_bytes)}, response ${kb(c.response_bytes)}` +
    (c.complete === false ? ' · incomplete (stream errored or disconnected)' : '')
}

const PART = { system: 'system prompt', tools: 'tools', model: 'model', settings: 'settings' }

/** One sentence naming what changed between two versions, from the content-free definition diff. */
export function diffText(d) {
  if (!d) return ''
  if (!d.available) return 'No definition record for one of these versions (supplied revisions have none), so the changed part cannot be named. Use Compare revision changes where content access allows it.'
  if (d.same || !(d.changed || []).length) return 'Same agent definition: nothing changed in the system prompt, tools, model or settings.'
  const parts = d.changed.map((p) => PART[p] || p)
  let text = `Changed: ${parts.join(', ')}.`
  if (d.changed.includes('tools')) {
    const n = (k) => Number(d[k] || 0)
    const t = []
    if (n('tools_added_count')) t.push(`${n('tools_added_count')} added`)
    if (n('tools_removed_count')) t.push(`${n('tools_removed_count')} removed`)
    if (n('tools_changed_count')) t.push(`${n('tools_changed_count')} changed`)
    if (t.length) text += ` Tools: ${t.join(', ')}.`
  }
  return text
}

const NOTICE = {
  content_cap_reached: 'Content capture stopped: the workspace size cap for captured content was reached. Metadata capture continues.',
  capture_content_sealed: 'Content capture refused: the privacy mode is Sealed, so only metadata was captured.',
  capture_content_storage_off: 'Content capture refused: content storage is off, so only metadata was captured.',
}

/** A capture notice row (`code`, `last_at`, `occurrences`) as a sentence; unknown codes are shown as their code. */
export function noticeText(n) {
  const base = NOTICE[n && n.code] || `Capture notice: ${(n && n.code) || 'unknown'}.`
  const times = Number(n && n.occurrences) > 1 ? ` (${n.occurrences} times)` : ''
  return `${base}${times}${n && n.last_at ? ` Last: ${n.last_at}.` : ''}`
}

/** The workflow_capture wording of a profile editor (the choices come from the API: clientsEditor.captureRows). */
export const CAPTURE_HELP = 'Off: nothing is recorded. Metadata: ids, counts and digests of the agent definition (system prompt, tools, model, settings), so you can see when it changed. Content: also the definition itself, encrypted. Message turns are never captured.'
export const CAPTURE_SEALED = 'Content is not available: this profile runs under Sealed, which keeps only a length and hash of content.'

/** Run page link target for a version the run used. */
export function versionHref(v) {
  return `/offline-eval/setups?workflow=${encodeURIComponent(v.workflow_id)}&version=${encodeURIComponent(v.version_id)}`
}

// Slice 4: approval only at promotion. Capture and versioning never wait for approval.
export const PROMOTION_TARGETS = [
  { value: 'regression_case', label: 'Regression case' },
  { value: 'baseline', label: 'Baseline' },
  { value: 'release_gate', label: 'Release gate' },
]
/** Wording of the approval policy choices; the choices themselves come from the API (`options`). */
export const APPROVAL_POLICY_LABEL = { manual: 'manual', rule: 'rule (same agent, no new tools or MCP servers)' }
export const APPROVAL_POLICY_HELP = 'Capture and versioning never wait for approval. Promotion to a regression case, baseline or release gate needs an approval for that exact version. Manual: a person approves each version. Rule: a version is approved automatically when it is the same agent with no new tools and no new MCP servers compared with the last approved version; anything else still needs a person.'
const RULE_REASON = {
  same_agent_no_new_tools: 'the rule will approve it on promotion (same agent, no new tools or MCP servers)',
  new_tools: 'the rule cannot approve it: it adds tools since the last approved version',
  new_mcp_servers: 'the rule cannot approve it: it adds MCP servers since the last approved version',
  no_approved_version: 'the rule cannot approve it: this agent has no approved version yet',
  definition_record_missing: 'the rule cannot approve it: this version has no definition record',
  approved_record_missing: 'the rule cannot approve it: the last approved version has no definition record',
  different_agent: 'the rule cannot approve it: the last approved version is another agent',
}

/** Approval state of one version (from GET …/approval) as a sentence: who or which rule approved it, or what is needed. */
export function approvalText(s) {
  if (!s) return ''
  const a = s.approval
  if (a && a.rule_id) return `Approved by rule ${a.rule_id} for digest ${String(a.digest).slice(0, 12)}.`
  if (a) return `Approved by a person for digest ${String(a.digest).slice(0, 12)}.`
  if (s.policy === 'rule' && s.rule) return `Not approved: ${RULE_REASON[s.rule.reason] || s.rule.reason}${s.rule.approve ? '.' : '; a person must approve it.'}`
  return 'Not approved. A person must approve this version before it can be promoted.'
}

/** Whether promotion can be attempted: approved, or the rule says it will approve. */
export function canPromote(s) {
  return !!(s && (s.approval || (s.policy === 'rule' && s.rule && s.rule.approve)))
}

export function promotionsText(s) {
  const p = (s && s.promotions) || []
  if (!p.length) return ''
  const name = Object.fromEntries(PROMOTION_TARGETS.map(t => [t.value, t.label.toLowerCase()]))
  return `Promoted to: ${p.map(x => name[x.target] || x.target).join(', ')}.`
}
