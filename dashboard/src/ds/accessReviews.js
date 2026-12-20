// Pure model of the access review screens and the access history (access plan, phase E). The server (Rust:
// cc_catalog::access_reviews, through /api/account/access-reviews*) decides every rule: who may create, decide, close or
// apply, what a snapshot holds, which removals are real revocations and which must change in the identity provider.
// This module only labels, groups and counts what it sent. A fixed-set field is a dropdown, never typed text.

export const SCOPE_KINDS = ['org', 'department', 'workspace']
export const SCOPE_LABEL = { org: 'Organization', department: 'Department', workspace: 'Workspace' }
export const DECISIONS = [
  { value: 'pending', label: 'Undecided' },
  { value: 'keep', label: 'Keep' },
  { value: 'remove', label: 'Remove' },
]

const REFUSALS = {
  not_scope_admin: 'Only an admin of the review\'s owner (the organization, the department or the workspace) can do this',
  own_access: 'Nobody decides on their own access: another admin must review it',
  review_closed: 'This review is closed',
  review_open: 'Close the review first: removals are applied from the final decisions',
  invalid_decision: 'A decision is Keep or Remove',
  invalid_name: 'Give the review a name of at most 120 characters',
  invalid_scope: 'Choose what the review covers',
  scope_not_found: 'That scope no longer exists',
  scope_too_large: 'That scope holds too many assignments for one review: review a department or a workspace instead',
  too_many_people: 'Too many people to snapshot in one review: review a department or a workspace instead',
  nothing_to_review: 'Nobody holds a reviewable assignment there',
  audit_unavailable: 'The change could not be audit-logged, so it was not made',
  review_not_found: 'This review does not exist, or is not yours to see',
  item_not_found: 'That line is not in this review',
}

export function refusalText(msg) {
  return REFUSALS[msg] || msg || 'The change failed'
}

// The scope <select>: the organization, then every department, then every workspace.
export function scopeOptions({ org, departments, workspaces } = {}) {
  const out = [{ value: `org:${(org && org.id) || 'org_default'}`, label: `Organization: ${(org && org.name) || 'whole organization'}` }]
  for (const d of departments || []) out.push({ value: `department:${d.id || d.department_id}`, label: `Department: ${d.name || d.id}` })
  for (const w of workspaces || []) out.push({ value: `workspace:${w.id}`, label: `Workspace: ${w.name || w.id}` })
  return out
}

export function splitScope(value) {
  const i = String(value || '').indexOf(':')
  return i < 0 ? { scope_kind: '', scope_id: '' } : { scope_kind: value.slice(0, i), scope_id: value.slice(i + 1) }
}

export function draftProblem(d) {
  if (!d || !String(d.name || '').trim()) return 'Name the review'
  if (!d.scope) return 'Choose what it covers'
  if (d.due && Number.isNaN(Date.parse(d.due))) return 'The due date is not a date'
  return ''
}

export function createBody(d) {
  const body = { name: String(d.name || '').trim(), ...splitScope(d.scope) }
  if (d.due) body.due_at = d.due
  return body
}

export function emptyDraft(scope = '') {
  return { name: '', scope, due: '' }
}

// progress: {total, decided, pending, remove} from the server.
export function progressView(p) {
  const total = (p && p.total) || 0
  const decided = (p && p.decided) || 0
  const pct = total ? Math.round((decided / total) * 100) : 0
  return { total, decided, pending: total - decided, remove: (p && p.remove) || 0, pct,
    label: total ? `${decided} of ${total} decided` : 'Nothing to review' }
}

export function dueView(review, now = Date.now()) {
  if (!review || !review.due_at) return { text: 'No due date', overdue: false }
  const t = Date.parse(review.due_at)
  if (Number.isNaN(t)) return { text: 'No due date', overdue: false }
  const day = new Date(t).toISOString().slice(0, 10)
  const overdue = review.status === 'open' && t < now
  return { text: overdue ? `Overdue since ${day}` : `Due ${day}`, overdue }
}

export function reviewRows(reviews, now = Date.now()) {
  return (reviews || []).map(r => ({ ...r, scopeLabel: `${SCOPE_LABEL[r.scope_kind] || r.scope_kind}: ${r.scope_id}`,
    progress: progressView(r.progress), due: dueView(r, now) }))
}

// A person's source as the server labels it, in words.
export function sourceText(source) {
  if (!source) return 'unknown'
  if (source === 'manual') return 'assigned by hand'
  if (source === 'delegation') return 'delegation'
  if (source === 'org-admin') return 'organization admin'
  if (source.startsWith('group:')) return `through group ${source.slice(6)} (managed by the identity provider)`
  if (source.startsWith('custom:')) return `custom role ${source.slice(7)}`
  return source
}

// Whether a removal of this item would be done here (a hand-made assignment) or must be done at the identity provider.
export function removalNote(item) {
  const s = item.source || ''
  if (s.startsWith('group:')) return `Needs an identity provider change: group ${s.slice(6)}`
  if (s === 'org-admin') return 'Needs an identity provider change'
  return ''
}

export function itemRows(items, filter = {}) {
  const q = String(filter.q || '').trim().toLowerCase()
  return (items || []).filter(i => {
    if (filter.decision && i.decision !== filter.decision) return false
    return !q || `${i.principal_id} ${i.node_id} ${i.role}`.toLowerCase().includes(q)
  }).map(i => ({ ...i, sourceText: sourceText(i.source), note_removal: removalNote(i), outcomeText: outcomeText(i.outcome) }))
}

export function outcomeText(o) {
  if (!o) return ''
  const [kind, ...rest] = String(o).split(':')
  const why = rest.join(':')
  if (kind === 'revoked') return 'Removed'
  if (kind === 'already_removed') return 'Already removed'
  if (kind === 'needs_idp_change') return why ? `Needs an identity provider change (group ${why})` : 'Needs an identity provider change'
  if (kind === 'not_removable') return `Not removed here${why ? `: ${why.replace(/_/g, ' ')}` : ''}`
  if (kind === 'failed') return `Failed${why ? `: ${why.replace(/_/g, ' ')}` : ''}`
  return o
}

// The select of one row: off when the review is closed.
export function decisionControl(review, item) {
  const closed = !review || review.status !== 'open'
  return { disabled: closed, reason: closed ? 'The review is closed' : '', value: item.decision || 'pending' }
}

export function canClose(review) {
  return !!review && review.status === 'open'
}

export function canApply(review, items) {
  if (!review || review.status !== 'closed') return false
  return (items || []).some(i => i.decision === 'remove' && !i.applied)
}

// The apply confirmation, from the server's dry run: exactly what would be revoked and what needs the IdP.
const VIA = { ws_member: 'workspace membership', custom_role: 'custom role assignment', delegation: 'delegation' }
export function planView(plan) {
  const p = plan || {}
  const revoke = (p.revocations || []).map(r => ({ id: r.item_id,
    text: `${r.principal}: ${r.role} on ${r.node_kind} ${r.node_id} (${VIA[r.via] || r.via}) will be revoked` }))
  const idp = (p.needs_idp_change || []).map(r => ({ id: r.item_id,
    text: `${r.principal}: ${r.role} on ${r.node_kind} ${r.node_id} comes from ${r.group ? `group ${r.group}` : 'the identity provider'}: change it there` }))
  const rest = (p.not_removable || []).map(r => ({ id: r.item_id,
    text: `${r.principal}: ${r.role} on ${r.node_kind} ${r.node_id} cannot be removed here (${String(r.reason || '').replace(/_/g, ' ')})` }))
  return { revoke, idp, rest, empty: !revoke.length && !idp.length && !rest.length }
}

export function applyButtonLabel(plan) {
  const n = ((plan && plan.revocations) || []).length
  return n ? `Revoke ${n} assignment${n === 1 ? '' : 's'}` : 'Record the outcome'
}

// The result of an apply, one line per item.
export function resultRows(results) {
  const WORD = { revoked: 'Removed', already_removed: 'Already removed', needs_idp_change: 'Needs identity provider change',
    not_removable: 'Not removed here', failed: 'Failed' }
  return (results || []).map(r => ({ ...r, word: WORD[r.status] || r.status,
    detail: r.group ? `group ${r.group}` : String(r.reason || '').replace(/_/g, ' ') }))
}

// ---- export and history ----

export const EXPORT_URL = '/api/account/access-report?format=csv'
export const EXPORT_NAME = 'effective-access.csv'
export const EXPORT_LABEL = 'Export effective access (CSV)'

const ACTION_LABEL = {
  user_create: 'Account created', user_update: 'Account changed', user_delete: 'Account deleted',
  user_password_reset: 'Password reset', ws_member_set: 'Workspace role set', ws_member_remove: 'Removed from workspace',
  ws_ownership_transfer: 'Workspace ownership transfer requested', ws_ownership_transferred: 'Workspace ownership transferred',
  workspace_delete: 'Workspace deletion requested', workspace_deleted: 'Workspace deleted',
  custom_role_change: 'Custom role change requested', custom_role_changed: 'Custom role changed',
  role_assignment_change: 'Role assignment requested', role_assignment_changed: 'Role assignment changed',
  delegation_grant: 'Delegation granted', delegation_revoke: 'Delegation revoked',
  instance_setting_change: 'Instance setting changed', group_mapping_set: 'Group mapping set',
  group_mapping_delete: 'Group mapping removed', role_mapping_set: 'Role mapping set', role_mapping_delete: 'Role mapping removed',
  access_review_create: 'Access review started', access_review_decide: 'Access review decision',
  access_review_close: 'Access review closed', access_review_apply: 'Access review applied',
}

export function historyRows(rows) {
  return (rows || []).map(r => {
    const d = r.detail || {}
    const bits = Object.entries(d).map(([k, v]) => `${k}=${v}`)
    const change = r.before != null || r.after != null ? `${r.before ?? '?'} → ${r.after ?? '?'}` : ''
    return { id: r.id, when: r.when, actor: r.actor, label: ACTION_LABEL[r.action] || r.action, action: r.action,
      stage: r.stage, subject: r.subject || '', node: r.node || '', change, summary: bits.join(' ') }
  })
}

export function historyQuery(principal, limit = 50) {
  const p = new URLSearchParams()
  if (principal) p.set('principal', principal)
  p.set('limit', String(limit))
  return `?${p.toString()}`
}
