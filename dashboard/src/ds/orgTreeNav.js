// Pure helpers of the Organization tree's navigation (plan 2026-11-23-organization-tree, "make the tree better"): the figures on a row,
// the remembered expansion, which nodes "Expand all" opens, and what the "+ Add" menu does. The SERVER (Rust cc-policy org_tree)
// decides every number, status word and which child may be added; nothing here decides access.

const EXPANDED_KEY = 'cc.orgtree.expanded'
const EXPANDED_CAP = 300
const EXPANDABLE_KINDS = ['org', 'department', 'workspace']

const usd = (v) => `$${Number(v || 0).toLocaleString('en-US', { minimumFractionDigits: v >= 100 ? 0 : 2, maximumFractionDigits: v >= 100 ? 0 : 2 })}`

/** The 2 or 3 numbers drawn on a row, as short words (a number is always printed with its unit, never a bare figure). */
export function rowFigures(node) {
  const b = node && node.badges
  if (!b) return []
  switch (node.kind) {
    case 'org': case 'department': case 'workspace': {
      const out = []
      if (typeof b.runs_24h === 'number') out.push({ key: 'runs', text: `${b.runs_24h} runs 24h`, title: 'Runs in the last 24 hours' })
      if (typeof b.spend_usd === 'number') out.push({ key: 'spend', text: usd(b.spend_usd), title: 'Spend this month' })
      if (b.issues) out.push({ key: 'alerts', text: `${b.issues} open`, title: `${b.issues} open ${b.issues === 1 ? 'alert' : 'alerts'}`, warn: true })
      return out
    }
    case 'agent': case 'workflow': {
      const out = [{ key: 'runs', text: `${b.runs || 0} runs 7d`, title: 'Runs in the last 7 days' }]
      if (typeof b.cost_usd === 'number') out.push({ key: 'spend', text: usd(b.cost_usd), title: 'Spend in the last 7 days' })
      if (b.incidents) out.push({ key: 'alerts', text: `${b.incidents} open`, title: 'Open incidents', warn: true })
      return out
    }
    case 'group': return typeof b.count === 'number' ? [{ key: 'count', text: String(b.count), title: 'How many' }] : []
    case 'application': return [b.environment, b.client_profile].filter(Boolean).map((t, i) => ({ key: `a${i}`, text: t, title: i ? 'Client profile' : 'Environment' }))
    default: return []
  }
}

/** Remembered expansion: the open node ids of this browser (never required: a blocked store means a fresh tree). */
export function loadExpanded(storage) {
  try {
    const raw = (storage || (typeof localStorage !== 'undefined' ? localStorage : null))?.getItem(EXPANDED_KEY)
    const list = raw ? JSON.parse(raw) : []
    return new Set(Array.isArray(list) ? list.filter(x => typeof x === 'string' && x.length <= 96).slice(0, EXPANDED_CAP) : [])
  } catch { return new Set() }
}
export function saveExpanded(ids, storage) {
  try {
    const s = storage || (typeof localStorage !== 'undefined' ? localStorage : null)
    if (s) s.setItem(EXPANDED_KEY, JSON.stringify([...ids].slice(-EXPANDED_CAP)))
  } catch { /* a blocked store: the expansion is simply not remembered */ }
}

/** Ids "Expand all" opens: every loaded organization, department and workspace that has children (groups open one by one, so a large
    workspace never loads all its agents at once). */
export function expandAllIds(state) {
  return Object.values((state && state.nodes) || {}).filter(n => EXPANDABLE_KINDS.includes(n.kind) && n.has_children && !n.breadcrumb).map(n => n.id)
}

/** Expanded ids whose children are not loaded yet (the ones to fetch after a restore or an "Expand all"). */
export function needsChildren(state, expanded, requested) {
  const out = []
  for (const id of expanded) {
    const n = state.nodes[id]
    if (n && n.has_children && !(state.children[id] || []).length && !(requested && requested.has(id))) out.push(id)
  }
  return out
}

/** What a "+ Add" item does: a page to open (`to`), or a tab of the same node (`tab`, with the step it starts on). */
export function addAction(item) {
  if (!item) return null
  if (item.to) return { type: 'link', to: item.to }
  if (item.tab) return { type: 'tab', tab: item.tab, step: item.kind === 'application' ? 'applications' : item.kind === 'client' ? 'clients' : '' }
  return null
}

/** A client or application leaf has no page of its own in the tree: opening it opens the Setup tab of its workspace on the right step. */
export function setupLeafTarget(node) {
  if (!node || (node.kind !== 'client' && node.kind !== 'application')) return null
  const ws = node.parent_id && node.parent_id.startsWith('grp:') ? node.parent_id.split(':')[1] : ''
  return ws ? { node: ws, tab: 'setup', step: node.kind === 'client' ? 'clients' : 'applications' } : null
}

/** The `?step=` of a search string: set, or removed when empty (the other parts of the URL are kept). */
export function withStep(search, step) {
  const p = new URLSearchParams(search || '')
  if (step) p.set('step', String(step).slice(0, 24)); else p.delete('step')
  const s = p.toString()
  return s ? `?${s}` : ''
}
export const stepOf = (search) => (new URLSearchParams(search || '').get('step') || '').slice(0, 24)

/** The step of the Setup tab named in the URL (`?step=`), or the first step that is not done, or the first. */
export function pickStep(steps, wanted) {
  const list = steps || []
  if (list.some(s => s.key === wanted)) return wanted
  return (list.find(s => !s.done) || list[0] || {}).key || ''
}
