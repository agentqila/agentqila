// The Organization tree page's pure logic (plan docs/superpowers/specs/2026-11-23-organization-tree.md). node --test.
// The SERVER (Rust `cc-policy` org_tree) decides who sees which node, every count, status word and setting provenance;
// nothing here decides access or inheritance. This module only holds what the response gave, turns it into the flat rows
// the accessible tree draws, windows long lists, and keeps the selection in the URL.

export const ROW_HEIGHT = 30
export const VIRTUALIZE_AFTER = 200
export const KIND_LABEL = { org: 'Organization', department: 'Department', workspace: 'Workspace', group: 'Group', catalog: 'Catalog', namespace: 'Namespace', agent: 'Agent', workflow: 'Workflow', client: 'Client', application: 'Application' }
export const KIND_MARK = { org: 'ORG', department: 'DP', workspace: 'WS', group: '', catalog: 'CT', namespace: 'NS', agent: 'AG', workflow: 'WF', client: 'CL', application: 'AP' }

// The organization's own name; the seed placeholder ("Organization") and an empty name read as "Your organization" (the server says the
// same in the tree: Rust org_tree org_label). Used by every place that used to print the bare word.
export const ORG_DEFAULT_LABEL = 'Your organization'
export const ORG_PLACEHOLDER = 'Organization'
export const orgNamed = (name) => { const n = String(name || '').trim(); return !!n && n !== ORG_PLACEHOLDER }
export const orgLabel = (name) => (orgNamed(name) ? String(name).trim() : ORG_DEFAULT_LABEL)
// The same rule the server applies (Rust org_name_check), so the form can say what is wrong before it sends: trimmed, 1 to 80
// characters, no control characters. The server stays the judge.
export function orgNameProblem(name) {
  const n = String(name || '').trim()
  if (!n) return 'Give the organization a name.'
  if ([...n].length > 80) return 'The name may have at most 80 characters.'
  if (/\p{Cc}/u.test(n)) return 'The name may not contain control characters.'
  return ''
}
// Status levels come from Rust; the UI maps a level to a design token class and ALWAYS prints a word with it (never colour alone).
export const LEVEL_TONE = { ok: 'text-emerald-300 border-emerald-400/40', warn: 'text-amber-300 border-amber-400/40', bad: 'text-red-300 border-red-400/40', none: 'text-gray-400 border-white/15' }
export const LEVEL_MARK = { ok: '●', warn: '▲', bad: '■', none: '○' }

export const emptyState = () => ({ nodes: {}, children: {}, pages: {}, roots: [] })

/** Merge a response's `nodes` and `pages` into the held tree (a page of children appends; a refetch of the same ids replaces them). */
export function mergeNodes(state, nodes, pages) {
  const next = { nodes: { ...state.nodes }, children: { ...state.children }, pages: { ...state.pages, ...(pages || {}) }, roots: [...state.roots] }
  for (const n of nodes || []) {
    next.nodes[n.id] = n
    const p = n.parent_id || ''
    const list = p ? (next.children[p] = [...(next.children[p] || [])]) : next.roots
    if (!list.includes(n.id)) list.push(n.id)
  }
  const order = (a, b) => (next.nodes[a].posinset || 0) - (next.nodes[b].posinset || 0)
  for (const k of Object.keys(next.children)) next.children[k] = [...next.children[k]].sort(order)
  return next
}

/** Drop everything below `id` (a refetch after a write starts clean). */
export function forget(state, id) {
  const next = { ...state, nodes: { ...state.nodes }, children: { ...state.children }, pages: { ...state.pages } }
  const drop = (p) => { for (const c of next.children[p] || []) { drop(c); delete next.nodes[c] } delete next.children[p]; delete next.pages[p] }
  drop(id)
  return next
}

/** The flat rows of the visible tree, depth first, for the accessible TreeView: expanded parents show their loaded children, a
 *  "Load more" row follows a partly loaded parent, a loading row stands in for children being fetched. */
export function rowsOf(state, { expanded = new Set(), loading = new Set() } = {}) {
  const out = []
  const walk = (id) => {
    const n = state.nodes[id]
    if (!n) return
    const open = expanded.has(id) && n.has_children
    out.push({ id, name: n.name, depth: n.depth || 0, hasChildren: !!n.has_children, expanded: open, kind: n.kind, node: n,
      posinset: n.posinset, setsize: n.setsize, selectable: n.selectable !== false, crumb: !!n.breadcrumb, match: !!n.match })
    if (!open) return
    for (const c of state.children[id] || []) walk(c)
    if (loading.has(id)) out.push({ id: `loading:${id}`, name: 'Loading…', depth: (n.depth || 0) + 1, loading: true, hasChildren: false, selectable: false })
    const pg = state.pages[id]
    if (pg && pg.next != null) {
      const left = (pg.total || 0) - (state.children[id] || []).length
      out.push({ id: `more:${id}`, name: `Load more (${left} more)`, depth: (n.depth || 0) + 1, loadMore: true, parent: id, hasChildren: false, selectable: false })
    }
  }
  for (const r of state.roots) walk(r)
  return out
}

/** Which rows to mount: all of them up to VIRTUALIZE_AFTER, else the window around the scroll position plus the focused row
 *  (so the roving focus never loses its element). `before`/`after` are the spacer heights that keep the scroll height true. */
export function windowRange({ total, scrollTop = 0, viewport = 480, rowHeight = ROW_HEIGHT, overscan = 12, focusIndex = -1, threshold = VIRTUALIZE_AFTER }) {
  if (total <= threshold) return { start: 0, end: total, before: 0, after: 0, extra: -1, windowed: false }
  const start = Math.max(0, Math.floor(scrollTop / rowHeight) - overscan)
  const end = Math.min(total, Math.ceil((scrollTop + viewport) / rowHeight) + overscan)
  const extra = focusIndex >= 0 && (focusIndex < start || focusIndex >= end) ? focusIndex : -1
  return { start, end, before: start * rowHeight, after: (total - end) * rowHeight, extra, windowed: true }
}

/** Type-ahead (ARIA treeview): the next row after `currentId` whose name starts with the typed text; wraps. */
export function typeAhead(rows, currentId, text) {
  const list = (rows || []).filter(r => r && !r.loading && !r.loadMore)
  const t = String(text || '').toLowerCase()
  if (!t || !list.length) return null
  const i = Math.max(0, list.findIndex(r => r.id === currentId))
  for (let k = 1; k <= list.length; k++) {
    const r = list[(i + k) % list.length]
    if (String(r.name || '').toLowerCase().startsWith(t)) return r.id
  }
  return null
}

/** The announcement for a selection (the server writes it; this is the fallback). */
export const announceOf = (sel) => (sel && sel.announce) || (sel ? `${sel.name}, ${KIND_LABEL[sel.kind] || sel.kind}` : '')

/** The "Looking at: <level>" line of a full page (Control tower, Cost) opened from a tree node: the link carries `?looking=org|department|workspace`;
 *  anything else is no chip. */
export function lookingFromSearch(search) {
  const v = new URLSearchParams(search || '').get('looking')
  return v === 'org' || v === 'department' || v === 'workspace' ? `Looking at: ${KIND_LABEL[v]}` : ''
}

/** The tree's state in the URL: `?node=<id>&tab=<tab>` (a link is shareable; a link the viewer may not open falls back). */
export function readUrl(search) {
  const p = new URLSearchParams(search || '')
  const tab = (p.get('tab') || '').slice(0, 24)
  return { node: (p.get('node') || '').slice(0, 96), tab: TAB_ALIAS[tab] || tab }
}
export function writeUrl(search, { node, tab }) {
  const p = new URLSearchParams(search || '')
  if (node) p.set('node', node); else p.delete('node')
  if (tab) p.set('tab', tab); else p.delete('tab')   // 'overview' is written too: with no tab the node opens on its landing tab (landingTab), not the Overview
  const s = p.toString()
  return s ? `?${s}` : ''
}

/** What the level switcher takes for a node: the server's `view_as_context` (level, department, workspace). */
export const levelOf = (sel) => {
  const c = (sel && sel.view_as_context) || {}
  return { level: c.level || '', department: c.department || '', workspace: c.workspace || '' }
}

/** The "Looking at" chip text for the current level choice, or '' when the tree set none. */
export function lookingAt(sel) {
  if (!sel) return ''
  return `Looking at: ${sel.name}`
}

/** The word shown for a status (`budget`, `compliance`, `incidents`): the server's word, never a colour on its own. */
export const statusWord = (s) => (s && s.word) || ''

/** A short count line for a node's badges. */
export function badgeLine(node) {
  const b = node && node.badges
  if (!b) return ''
  if (node.kind === 'agent' || node.kind === 'workflow') return [`${b.runs || 0} runs`, typeof b.cost_usd === 'number' ? usd(b.cost_usd) : ''].filter(Boolean).join(' · ')
  if (node.kind === 'group') return typeof b.count === 'number' ? `${b.count}` : ''
  const parts = []
  if (node.kind !== 'workspace' && typeof b.workspaces === 'number') parts.push(`${b.workspaces} ws`)
  if (typeof b.people === 'number') parts.push(`${b.people} people`)
  if (b.issues) parts.push(`${b.issues} open`)
  return parts.join(' · ')
}

/** The tabs this build draws (the server lists all six; a tab is drawn once its panel exists). */
export const SHIPPED_TABS = ['overview', 'setup', 'members', 'monitor', 'cost', 'features', 'connectors', 'compliance']

/** The old Budget tab key: a link with ?tab=budget opens Cost. */
export const TAB_ALIAS = { budget: 'cost' }

/** Tabs the page draws: the server's list; the Overview is always first. */
export const tabKeys = (tabs) => (tabs || []).map(t => t.key)
/** The tab a node opens on when the link names none: the first working tab (Setup, then Members, then Monitor) so the Admin area never lands on the
 *  Overview, whose tiles and list the scope sidebar and the console already show; a node with no such tab (a leaf) opens on its first tab. The
 *  Overview stays one click away (?tab=overview). */
export const DEFAULT_TABS = ['setup', 'members', 'monitor']
export const landingTab = (tabs) => { const k = tabKeys(tabs); return DEFAULT_TABS.find(t => k.includes(t)) || k.find(t => t !== 'overview') || k[0] || 'overview' }
export const pickTab = (tabs, wanted) => { const w = TAB_ALIAS[wanted] || wanted; return tabKeys(tabs).includes(w) ? w : landingTab(tabs) }

/** The ids to expand for a search answer (matches plus their ancestors), and the nodes' own expanded state after a path. */
export const expandFor = (resp) => new Set([...(resp && resp.matches ? resp.matches.expand : []), ...((resp && resp.path) || [])])

/** The note when a remembered or linked node could not be opened (the server refused it). */
export const FALLBACK_NOTE = 'You cannot open that node, so this is the highest one you can.'

// ---- the level switcher coupling (plan O9) ----------------------------------------------------------------------------
// Selecting a node remembers its level for the pages that are looked at from a level (the same remembered choice the level
// switcher keeps per page, ds/viewLevel.js saveLevel), so jumping to Runs or Cost afterwards shows that node. One way and
// explicit: a visible "Looking at" chip and a "Back to my default" action that forgets exactly what the tree wrote.
export const LEVELED_PAGES = ['overview', 'runs', 'cost', 'guard', 'quality', 'control-tower']
export const LOOKING_KEY = 'cc_tree_looking'

/** What a selection writes: [{page, level, department}] for each leveled page (the server re-checks every request). */
export function levelWrites(sel, pages = LEVELED_PAGES) {
  const { level, department } = levelOf(sel)
  if (!level) return []
  return pages.map(page => ({ page, level, department: level === 'department' ? department : '' }))
}

export function loadLooking(storage) {
  try {
    const v = JSON.parse((storage || globalThis.localStorage).getItem(LOOKING_KEY) || 'null')
    return v && typeof v.node === 'string' && typeof v.name === 'string' ? v : null
  } catch { return null }
}
export function saveLooking(sel, storage) {
  try { (storage || globalThis.localStorage).setItem(LOOKING_KEY, JSON.stringify({ node: sel.id, name: sel.name, kind: sel.kind, ...levelOf(sel) })) } catch { /* nothing remembered */ }
}
export function clearLooking(storage) {
  try { (storage || globalThis.localStorage).removeItem(LOOKING_KEY) } catch { /* nothing remembered */ }
}

/** Money for the budget tab (whole dollars above 100, cents below). */
export function usd(v) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  const n = Number(v)
  return `$${Math.abs(n) >= 100 ? Math.round(n).toLocaleString('en-US') : n.toFixed(2)}`
}
