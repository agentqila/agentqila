// Pure helpers over audit rows ({id, timestamp, action, resource_id, detail, actor}) from GET /api/audit:
// the compliance search and the change log. Nothing here invents data: a before/after is shown only when the row's
// detail carries {"old":..,"new":..}; a decision only when the detail carries status=NNN.

export const CHANGE_TYPES = [
  { value: 'rule', label: 'Rules' },
  { value: 'policy', label: 'Policy' },
  { value: 'grant', label: 'Grants' },
  { value: 'budget', label: 'Budgets' },
  { value: 'access', label: 'Users and access' },
  { value: 'other', label: 'Other' },
]

const WRITE = /^(POST|PUT|PATCH|DELETE) /
const NAMED_WRITES = /^(budget|quota|cost_settings|context_budgets|runtime)\.|^(user_create|user_update|user_delete|restore_content)$/

/** Is the row a change (an HTTP write or a named setting change), not a read or a sign-in? */
export function isChange(a) {
  const act = String((a && a.action) || '')
  return WRITE.test(act) || NAMED_WRITES.test(act)
}

/** rule | policy | grant | budget | access | other, from the action and resource. */
export function changeType(a) {
  const act = String((a && a.action) || '')
  const path = act.replace(/^[A-Z]+ /, '')
  if (/^(budget|quota|cost_settings|context_budgets)\./.test(act) || /budget|quota/.test(path)) return 'budget'
  if (/^\/api\/rules|^\/api\/guard|^\/api\/breakpoints/.test(path)) return 'rule'
  if (/grants/.test(path)) return 'grant'
  if (/tool-policy|tools|runtime|bindings/.test(path) || act === 'runtime.set') return 'policy'
  if (/^user_/.test(act) || /^\/api\/auth|^\/scim|identity|tokens/.test(path)) return 'access'
  return 'other'
}

function parse(detail) {
  try { const d = JSON.parse(detail); return d && typeof d === 'object' ? d : null } catch { return null }
}

/** {code, label} from a detail like 'status=403'; null when the row has none. */
export function decisionOf(a) {
  const m = /status=(\d{3})/.exec(String((a && a.detail) || ''))
  if (!m) return null
  const code = Number(m[1])
  return { code, label: code < 300 ? 'Applied' : code === 401 || code === 403 ? 'Denied' : 'Failed' }
}

/** {old, new} when the detail holds a recorded before/after, else null. */
export function beforeAfter(a) {
  const d = parse(a && a.detail)
  return d && ('old' in d || 'new' in d) ? { old: d.old ?? null, new: d.new ?? null } : null
}

const short = v => { const s = typeof v === 'string' ? v : JSON.stringify(v); return s.length > 60 ? s.slice(0, 57) + '...' : s }

/** One short line: what changed. */
export function summary(a) {
  const act = String((a && a.action) || '')
  const res = a && a.resource_id ? ` ${a.resource_id}` : ''
  const ba = beforeAfter(a)
  if (ba) return `${act}${res}: ${ba.old == null ? 'none' : short(ba.old)} -> ${ba.new == null ? 'removed' : short(ba.new)}`
  const d = decisionOf(a)
  return `${act}${res}${d ? ` (${d.label.toLowerCase()}, status ${d.code})` : a && a.detail ? `: ${short(a.detail)}` : ''}`
}

/** Change rows, newest first, with type/decision/summary/diff added; `type` '' keeps all types. */
export function changeRows(rows, type = '') {
  return (Array.isArray(rows) ? rows : []).filter(isChange)
    .map(a => ({ ...a, type: changeType(a), decision: decisionOf(a), summary: summary(a), diff: beforeAfter(a) }))
    .filter(r => !type || r.type === type)
    .sort((x, y) => String(y.timestamp).localeCompare(String(x.timestamp)))
}

/** Counts by decision for the audit trail: {applied, denied, failed, other}. */
export function decisionCounts(rows) {
  const out = { applied: 0, denied: 0, failed: 0, other: 0 }
  for (const a of Array.isArray(rows) ? rows : []) {
    const d = decisionOf(a)
    if (!d) out.other += 1
    else out[d.label.toLowerCase()] += 1
  }
  return out
}
