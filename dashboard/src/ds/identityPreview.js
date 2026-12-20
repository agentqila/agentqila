// Pure model of the Identity page's mapping draft, impact preview and drift report (access plan, phase D). The server
// decides everything (Rust: cc_catalog::idp_preview, through POST /api/account/identity/mappings/preview and GET
// /api/account/identity/drift); this module only keeps the draft, says whether Save is allowed, shapes the rows and
// words a refusal. A fixed-set field is a dropdown.

export const WS_ROLES = ['admin', 'operator', 'viewer']
export const ORG_ROLES = ['admin', 'operator', 'viewer']

export const emptyDraft = () => ({ ws_set: [], ws_remove: [], role_set: [], role_remove: [] })

export const isEmpty = d => !d || ['ws_set', 'ws_remove', 'role_set', 'role_remove'].every(k => !(d[k] || []).length)

const wsKey = m => `${m.group}/${m.workspace}`
const without = (list, pred) => list.filter(x => !pred(x))

/** Stable text of a draft: the same edit always gives the same key (order of staging does not matter). */
export function draftKey(d) {
  const sort = (list, key) => [...(list || [])].sort((a, b) => key(a).localeCompare(key(b)))
  return JSON.stringify({
    ws_set: sort(d.ws_set, m => wsKey(m)).map(m => [m.group, m.workspace, m.ws_role]),
    ws_remove: sort(d.ws_remove, m => wsKey(m)).map(m => [m.group, m.workspace]),
    role_set: sort(d.role_set, m => m.group).map(m => [m.group, m.role]),
    role_remove: sort(d.role_remove, m => m.group).map(m => [m.group]),
  })
}

/** Stage "group gets ws_role in workspace". Staging what is already stored (or what a pending removal undoes) leaves the
 *  draft unchanged. `current` is the stored list of {group, workspace, ws_role}. */
export function stageWsSet(draft, current, m) {
  const stored = (current || []).find(c => c.group === m.group && c.workspace === m.workspace)
  const next = { ...draft,
    ws_remove: without(draft.ws_remove, r => wsKey(r) === wsKey(m)),
    ws_set: without(draft.ws_set, r => wsKey(r) === wsKey(m)) }
  if (!stored || stored.ws_role !== m.ws_role) next.ws_set = [...next.ws_set, { group: m.group, workspace: m.workspace, ws_role: m.ws_role }]
  return next
}

/** Stage the removal of a stored mapping (a second click on a staged removal takes it back). */
export function stageWsRemove(draft, current, m) {
  const staged = draft.ws_remove.some(r => wsKey(r) === wsKey(m))
  const base = { ...draft, ws_set: without(draft.ws_set, r => wsKey(r) === wsKey(m)) }
  if (staged) return { ...base, ws_remove: without(draft.ws_remove, r => wsKey(r) === wsKey(m)) }
  const stored = (current || []).some(c => c.group === m.group && c.workspace === m.workspace)
  return stored ? { ...base, ws_remove: [...draft.ws_remove, { group: m.group, workspace: m.workspace }] } : base
}

export function stageRoleSet(draft, current, m) {
  const stored = (current || []).find(c => c.group === m.group)
  const next = { ...draft, role_remove: without(draft.role_remove, r => r.group === m.group),
    role_set: without(draft.role_set, r => r.group === m.group) }
  if (!stored || stored.role !== m.role) next.role_set = [...next.role_set, { group: m.group, role: m.role }]
  return next
}

export function stageRoleRemove(draft, current, m) {
  const staged = draft.role_remove.some(r => r.group === m.group)
  const base = { ...draft, role_set: without(draft.role_set, r => r.group === m.group) }
  if (staged) return { ...base, role_remove: without(draft.role_remove, r => r.group === m.group) }
  const stored = (current || []).some(c => c.group === m.group)
  return stored ? { ...base, role_remove: [...draft.role_remove, { group: m.group }] } : base
}

/** The request body of the preview: the four lists, nothing else. */
export const previewBody = d => ({ ws_set: d.ws_set, ws_remove: d.ws_remove, role_set: d.role_set, role_remove: d.role_remove })

/** Save is allowed only for a non-empty draft whose exact content was previewed (`previewedKey` = draftKey at the time of
 *  the last successful preview). Returns `{ok, reason}`; the reason is what the disabled button says. */
export function saveState(draft, previewedKey) {
  if (isEmpty(draft)) return { ok: false, reason: 'No changes to save' }
  if (previewedKey !== draftKey(draft)) return { ok: false, reason: 'Preview the impact of these changes first' }
  return { ok: true, reason: '' }
}

/** The api calls Save makes, in order: sets first, then removals. Each is `[method name, ...args]` on accountApi. */
export function saveCalls(d) {
  return [
    ...d.ws_set.map(m => ['identityPutGroupMapping', m.group, m.workspace, m.ws_role]),
    ...d.role_set.map(m => ['identityPutRoleMapping', m.group, m.role]),
    ...d.ws_remove.map(m => ['identityDeleteGroupMapping', m.group, m.workspace]),
    ...d.role_remove.map(m => ['identityDeleteRoleMapping', m.group]),
  ]
}

/** One line per staged edit, for the draft box. `gname` / `wname` turn ids into names. */
export function draftLines(d, gname = x => x, wname = x => x) {
  return [
    ...d.ws_set.map(m => ({ key: 'ws+' + wsKey(m), text: `${gname(m.group)} gets ${m.ws_role} in ${wname(m.workspace)}` })),
    ...d.ws_remove.map(m => ({ key: 'ws-' + wsKey(m), text: `${gname(m.group)} no longer maps to ${wname(m.workspace)}` })),
    ...d.role_set.map(m => ({ key: 'r+' + m.group, text: `${gname(m.group)} gives the organization role ${m.role}` })),
    ...d.role_remove.map(m => ({ key: 'r-' + m.group, text: `${gname(m.group)} no longer gives an organization role` })),
  ]
}

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`

/** The sentence over the impact table. */
export function previewSummary(res) {
  const c = (res && res.counts) || {}
  if (!c.people_affected) return 'No one gains, loses or changes access.'
  const parts = []
  if (c.people_gain) parts.push(`${plural(c.people_gain, 'person gains', 'people gain')} access`)
  if (c.people_lose) parts.push(`${plural(c.people_lose, 'person loses', 'people lose')} access`)
  if (c.people_change) parts.push(`${plural(c.people_change, 'person changes', 'people change')} role`)
  return `${parts.join(', ')} (${plural(c.people_affected, 'person', 'people')} affected)`
}

/** Notes shown with the table: a list cut at the limit, or a read cut by the people limit. */
export function previewNotes(res) {
  const notes = []
  if (res && res.truncated) notes.push(`Showing the first ${res.limit} affected people; the counts cover everyone.`)
  if (res && res.partial) notes.push(`Only the first ${res.people_limit} people were read; the counts are incomplete.`)
  return notes
}

const roleText = side => (side && side.role) || 'none'
const KIND_TEXT = { gain: 'Gains access', lose: 'Loses access', change: 'Changes role' }

/** Table rows of the preview. */
export function impactRows(rows) {
  return (rows || []).map(r => ({
    key: `${r.person}/${r.node_id}`, person: r.person, name: r.name || r.person,
    node: r.node_kind === 'org' ? 'Organization' : r.node_name || r.node_id,
    kind: r.kind, label: KIND_TEXT[r.kind] || r.kind,
    direction: r.direction || '', before: roleText(r.before), after: roleText(r.after),
    capped: !!(r.after && r.after.capped),
    cappedNote: r.after && r.after.capped ? `mapped ${r.after.stored_role}, capped to ${r.after.role} by the org role` : '',
    why: r.why || '',
  }))
}

const REFUSALS = {
  unknown_group: 'That group is not a known active group',
  unknown_workspace: 'That workspace does not exist or is archived',
  invalid_role: 'The role must be admin, operator or viewer',
  invalid_ws_role: 'The workspace role must be admin, operator or viewer',
  invalid_request: 'The change could not be read',
}
export const refusalText = code => REFUSALS[code] || code || 'The preview failed'

// -- drift ---------------------------------------------------------------------------------------------------------

export const DRIFT_KINDS = [
  { value: 'org_role_override', label: 'Manual organization role' },
  { value: 'org_role_stale', label: 'Organization role out of sync' },
  { value: 'ws_role_override', label: 'Manual workspace role' },
  { value: 'ws_membership_stale', label: 'Workspace membership out of sync' },
  { value: 'ws_role_above_org_role', label: 'Workspace role above org role' },
  { value: 'no_mapped_role', label: 'Provisioned, no mapped role' },
  { value: 'empty_group', label: 'Mapped group without members' },
  { value: 'deleted_workspace', label: 'Mapping to a deleted workspace' },
  { value: 'archived_workspace', label: 'Mapping to an archived workspace' },
]
const KIND_LABEL = Object.fromEntries(DRIFT_KINDS.map(k => [k.value, k.label]))

/** Drift rows for the table, filtered by kind ('' = all). */
export function driftRows(rows, kind = '') {
  return (rows || []).filter(r => !kind || r.kind === kind).map(r => ({
    key: [r.kind, r.subject, r.node_id || ''].join('|'), kind: r.kind, label: KIND_LABEL[r.kind] || r.kind,
    subject: r.subject_name && r.subject_name !== r.subject ? `${r.subject_name} (${r.subject})` : r.subject,
    subjectKind: r.subject_kind, node: r.node_id || '',
    expected: r.expected == null ? '' : String(r.expected), actual: r.actual == null ? '' : String(r.actual),
    reason: r.reason, action: r.action,
  }))
}

/** Kinds present, with counts, for the filter dropdown (only kinds that occur). */
export function driftKindOptions(counts) {
  const by = (counts && counts.by_kind) || {}
  return DRIFT_KINDS.filter(k => by[k.value]).map(k => ({ value: k.value, label: `${k.label} (${by[k.value]})` }))
}

export function driftSummary(res) {
  const c = (res && res.counts) || {}
  if (!c.total) return 'Everyone matches the current mappings.'
  return `${plural(c.total, 'finding', 'findings')}${res.truncated ? `; showing the first ${res.limit}` : ''}`
}
