// The scope tree's model (spec 2026-11-25-scope-tree-sidebar.md; the interactive wireframe is the reference). Pure functions, no React,
// node --test. The SERVER decides which nodes the person sees, every badge and which node is openable (GET /api/account/org-tree, Rust
// org_tree); this file orders, filters, folds and pages what it was given. Nothing here decides access.
//
//   tree  = buildTree(nodes)          { byId: {id: node}, rootId }
//   node  = { id, kind: org|department|workspace, name, parentId, kids: [id], canOpen, issues, spend, wsCount, view }
//   ctx   = the viewer's UI state (see defaultCtx): current folder, tab, page, search, sort, filters, open keys, shown counts, hidden keys.
//   rows  = buildRows(tree, ctx, pagesFor)   a nested description the React component draws one for one.
import { byOrder } from './scopePrefsOps.js'

export const PAGE = 15        // children shown per folder before "Show 15 more"
export const MAX_HITS = 40    // children shown while a search or filter is on
export const KIND_WORD = { org: 'Organization', department: 'Department', workspace: 'Workspace' }
export const SORTS = [['name', 'Name'], ['spend', 'Spend'], ['issues', 'Issues'], ['custom', 'Custom']]
export const SHOWS = [['all', 'All'], ['issues', 'Needs attention'], ['starred', 'Starred'], ['spend', 'Spend threshold']]
export const SPEND_STEPS = [1, 10, 100, 1000]

const KINDS = ['org', 'department', 'workspace']
const num = (x) => (typeof x === 'number' && Number.isFinite(x) ? x : 0)

/** The name a folder is shown with: its own name, else (the server sent none, or only its generated id) a readable word for its kind.
 *  Stored data is never changed; the id stays in the tooltip. */
const GENERATED_ID = /^(dep|ws|org|dept|wsp)[_-][0-9a-f]{6,}$/i
const NO_NAME = { department: 'Unnamed department', workspace: 'Unnamed workspace', org: 'Unnamed organization' }
export function displayName(kind, id, name) {
  const t = String(name == null ? '' : name).trim()
  if (t && !(t === id && GENERATED_ID.test(t))) return { name: t, unnamed: false }
  return { name: NO_NAME[kind] || String(id), unnamed: true }
}

/** The nodes of GET /api/account/org-tree (any depth; agents, groups and the rest are not part of the sidebar tree). */
export function buildTree(nodes) {
  const byId = {}
  for (const n of nodes || []) {
    if (!n || typeof n.id !== 'string' || !KINDS.includes(n.kind)) continue
    const b = n.badges || {}
    byId[n.id] = {
      id: n.id, kind: n.kind, ...displayName(n.kind, n.id, n.name), rawName: n.name == null ? '' : String(n.name), parentId: n.parent_id || null, kids: [],
      canOpen: n.selectable !== false && !n.breadcrumb,
      issues: num(b.issues), spend: num(b.spend_usd), wsCount: n.kind === 'workspace' ? 1 : num(b.workspaces),
      hasChildren: !!n.has_children, view: (n.links && n.links.view) || null,
    }
  }
  let rootId = null
  for (const n of Object.values(byId)) {
    if (n.parentId && byId[n.parentId]) byId[n.parentId].kids.push(n.id)
    else if (!rootId || n.kind === 'org') rootId = n.id
  }
  return { byId, rootId }
}

/** Fold more nodes in (a page of children, search hits): the same ids are replaced. */
export function mergeTree(tree, nodes) {
  const prev = Object.values(tree.byId).map(n => ({ id: n.id, kind: n.kind, name: n.rawName, parent_id: n.parentId, selectable: n.canOpen,
    badges: { issues: n.issues, spend_usd: n.spend, workspaces: n.wsCount }, has_children: n.hasChildren, links: n.view ? { view: n.view } : undefined }))
  const ids = new Set((nodes || []).map(n => n && n.id))
  return buildTree([...prev.filter(n => !ids.has(n.id)), ...(nodes || [])])
}

export const levelOf = (n) => (n.kind === 'org' ? 'o' : n.kind === 'department' ? 'd' : 'w')
export const get = (tree, id) => (id ? tree.byId[id] || null : null)

/** Is `id` the folder `ancestorId` or inside it? */
export function under(tree, id, ancestorId) {
  for (let x = get(tree, id); x; x = get(tree, x.parentId)) if (x.id === ancestorId) return true
  return false
}
/** The names from the organization down to `id`. */
export function pathOf(tree, id) {
  const out = []
  for (let x = get(tree, id); x; x = get(tree, x.parentId)) out.unshift(x)
  return out
}

/** The folder that hides `id` (itself or an ancestor), or null. Hiding a folder hides everything inside it. */
export function hiddenVia(tree, hiddenKeys, id) {
  for (let x = get(tree, id); x; x = get(tree, x.parentId)) if (hiddenKeys.has(`n:${x.id}`)) return x
  return null
}
/** The organization and the folder you are in (or under) cannot be hidden. */
export const canHideNode = (tree, id, curId) => { const n = get(tree, id); return !!n && n.kind !== 'org' && !(curId && under(tree, curId, id)) }

export function defaultCtx() {
  return { cur: null, tab: 'ws', page: '', q: '', sortBy: 'name', showF: 'all', deptF: 'all', spendMin: SPEND_STEPS[1],
    open: new Set(), shown: {}, hidden: new Set(), showHidden: false, stars: new Set(), order: {}, pageOrder: {} }
}
export const filtersOn = (ctx) => ctx.showF !== 'all' || ctx.deptF !== 'all'
export const forced = (ctx) => !!ctx.q || filtersOn(ctx)

function passShow(n, ctx) {
  if (ctx.showF === 'issues') return n.issues > 0
  if (ctx.showF === 'starred') return ctx.stars.has(n.id)
  if (ctx.showF === 'spend') return n.spend >= ctx.spendMin
  return true
}
const nameHit = (n, ctx) => !!ctx.q && n.name.toLowerCase().includes(ctx.q.toLowerCase())

/** Does this folder (or something below it) match the search and the filters? Hidden ones only count while they are shown. */
export function nodeMatches(tree, id, ctx) {
  const n = get(tree, id)
  if (!n) return false
  if (n.kind === 'workspace') {
    const p = get(tree, n.parentId)
    return (!ctx.q || nameHit(n, ctx)) && passShow(n, ctx) && (ctx.deptF === 'all' || (!!p && p.id === ctx.deptF)) && (ctx.showHidden || !hiddenVia(tree, ctx.hidden, id))
  }
  if (!forced(ctx)) return true
  if (n.kind === 'department' && ctx.deptF !== 'all' && n.id !== ctx.deptF) return false
  return n.kids.some(k => nodeMatches(tree, k, ctx)) || (nameHit(n, ctx) && ctx.showF === 'all')
}

const cmpName = (a, b) => a.name.localeCompare(b.name)
/** The children of a folder in the chosen order. `custom` uses the person's saved order; what it does not list follows by name. */
export function sortKids(tree, parentId, ids, ctx) {
  const k = ids.map(i => tree.byId[i]).filter(Boolean)
  if (ctx.sortBy === 'custom') return byOrder(k.sort(cmpName), ctx.order[parentId], n => n.id).map(n => n.id)
  if (ctx.sortBy === 'spend') return k.sort((a, b) => b.spend - a.spend || cmpName(a, b)).map(n => n.id)
  if (ctx.sortBy === 'issues') return k.sort((a, b) => b.issues - a.issues || cmpName(a, b)).map(n => n.id)
  return k.sort(cmpName).map(n => n.id)
}

/** The siblings as the person sees them now (what Move up / down and drag work on). */
export function visibleKids(tree, parentId, ctx) {
  const p = get(tree, parentId)
  if (!p) return []
  return sortKids(tree, parentId, p.kids.filter(k => nodeMatches(tree, k, ctx) && (ctx.showHidden || !hiddenVia(tree, ctx.hidden, k))), ctx)
}
/** A new order of the visible siblings, completed with the hidden ones (in their old order) so nothing is lost. */
export function completeOrder(tree, parentId, ctx, visibleIds) {
  const p = get(tree, parentId)
  const rest = sortKids(tree, parentId, p.kids.filter(k => !visibleIds.includes(k)), { ...ctx, sortBy: 'custom' })
  return [...visibleIds, ...rest]
}

/** Focus on the branch: below a folder that holds the current one, only the child on the path stays (the others fold into
 *  "Show N others in <folder>"). Search and filters always show every match. */
export function focusKids(tree, node, list, ctx) {
  const cur = get(tree, ctx.cur)
  if (forced(ctx) || !cur || cur.id === node.id || !under(tree, cur.id, node.id)) return { list, others: 0, on: false }
  if (ctx.open.has(`${node.id}|all`)) return { list, others: 0, on: true }
  const keep = list.filter(k => under(tree, cur.id, k))
  return keep.length ? { list: keep, others: list.length - keep.length, on: false } : { list, others: 0, on: false }
}

/** "Showing N of M workspaces" while something filters; "M workspaces" otherwise. */
export function countLine(tree, ctx) {
  const all = Object.values(tree.byId).filter(n => n.kind === 'workspace' && (ctx.showHidden || !hiddenVia(tree, ctx.hidden, n.id)))
  const shown = all.filter(n => nodeMatches(tree, n.id, ctx)).length
  const w = (n) => `${n} workspace${n === 1 ? '' : 's'}`
  return forced(ctx) ? `Showing ${shown} of ${w(all.length)}` : w(all.length)
}

/** The chips above the tree: starred then recent folders the person may still open and has not hidden. */
export function chipNodes(tree, ids, ctx) {
  return ids.map(i => get(tree, i)).filter(n => n && n.canOpen && n.kind !== 'org' && (ctx.showHidden || !hiddenVia(tree, ctx.hidden, n.id)))
}

// ---- opening and selecting ----
const dropKeys = (open, id) => { open.delete(id); open.delete(`${id}|kids`); open.delete(`${id}|groups`); open.delete(`${id}|all`) }

/** Everything below `id` folds again (each level shows only its own pages); the path above stays open. */
export function collapseBelow(tree, open, shown, id) {
  const o = new Set(open)
  const s = { ...shown }
  const f = (k) => { dropKeys(o, k.id); delete s[k.id]; k.kids.forEach(c => f(tree.byId[c])) }
  const n = get(tree, id)
  if (n) { n.kids.forEach(c => f(tree.byId[c])); o.delete(`${id}|kids`); o.delete(`${id}|groups`); delete s[id] }
  return { open: o, shown: s }
}
/** Open the ancestors of `id` (and their child lists) so the folder is visible. */
export function openPath(tree, open, id) {
  const o = new Set(open)
  for (let x = get(tree, get(tree, id) && get(tree, id).parentId); x; x = get(tree, x.parentId)) { o.add(x.id); o.add(`${x.id}|kids`) }
  return o
}
/** Selecting a folder: it becomes the scope, its path opens and what is below it folds (when the folder changed). */
export function selectNode(tree, ctx, id, { page, tab } = {}) {
  const n = get(tree, id)
  if (!n || !n.canOpen) return ctx
  const changed = ctx.cur !== id
  let { open, shown } = ctx
  open = openPath(tree, open, id)
  if (changed) ({ open, shown } = collapseBelow(tree, open, shown, id))
  open.add(id)
  return { ...ctx, cur: id, open, shown, tab: tab || ctx.tab, page: page === undefined ? ctx.page : page }
}

/** "Collapse everything else": only the path to the folder stays open. */
export function collapseOthers(tree, ctx, id) {
  const open = new Set()
  open.add(id)
  for (let x = get(tree, get(tree, id) && get(tree, id).parentId); x; x = get(tree, x.parentId)) { open.add(x.id); open.add(`${x.id}|kids`) }
  return { ...ctx, open }
}

// ---- the rows ----
export const kidsLabel = (tree, n, count) => {
  const kinds = new Set(n.kids.map(k => tree.byId[k].kind))
  const word = kinds.size === 1 && kinds.has('workspace') ? 'Workspaces' : kinds.size === 1 && kinds.has('department') ? 'Departments' : 'Departments and workspaces'
  return `${word} (${count})`
}

/**
 * The nested rows of the tree. `pagesFor(node)` gives the folder's pages as [{id, label, items:[...]}] (ds/folderPages.js); `groupRowsOf`
 * turns them into the compact group rows. Row types:
 *   node   {id, node, depth, can, current, open, hasChildren, hidden, starred, children: [group | more-groups | kids]}
 *   group  {key, ..., items}   more-groups {label}   kids {key, label, open, children: [node | others | more]}
 */
export function buildRows(tree, ctx, { pagesFor, groupRowsOf }) {
  const isForced = forced(ctx)
  const nodeRow = (id, depth) => {
    const n = tree.byId[id]
    if (!n || !nodeMatches(tree, id, ctx)) return null
    const via = hiddenVia(tree, ctx.hidden, id)
    if (via && !ctx.showHidden) return null
    const can = n.canOpen
    const sel = ctx.cur === id
    const vis = n.kids.filter(k => nodeMatches(tree, k, ctx) && (ctx.showHidden || !hiddenVia(tree, ctx.hidden, k)))
    const groups = can && sel ? pagesFor(n) : []
    const hasChildren = vis.length > 0 || groups.length > 0
    const open = isForced ? true : ctx.open.has(id)
    const row = { type: 'node', id, key: id, node: n, depth, can, current: sel, open, hasChildren, hidden: !!via, hiddenBy: via, starred: ctx.stars.has(id), children: [] }
    if (!(hasChildren && open)) return row
    if (groups.length) {
      const g = groupRowsOf(n, groups, ctx)
      row.children.push(...g.rows)
      if (g.more) row.children.push({ type: 'more-groups', key: `${id}|groups`, nodeId: id, label: g.more.expanded ? 'Show fewer groups' : `Show ${g.more.count} more group${g.more.count > 1 ? 's' : ''}`, expanded: g.more.expanded })
    }
    if (vis.length) {
      const key = `${id}|kids`
      const kOpen = isForced ? true : ctx.open.has(key)
      const kids = { type: 'kids', key, nodeId: id, label: kidsLabel(tree, n, vis.length), open: kOpen, children: [] }
      if (kOpen) {
        const fp = focusKids(tree, n, sortKids(tree, id, vis, ctx), ctx)
        const limit = isForced ? MAX_HITS : (ctx.shown[id] || PAGE)
        for (const k of fp.list.slice(0, limit)) { const r = nodeRow(k, depth + 1); if (r) kids.children.push(r) }
        if (fp.others > 0 || fp.on) kids.children.push({ type: 'others', key: `${id}|all`, nodeId: id, on: fp.on, label: fp.on ? 'Show only the current branch' : `Show ${fp.others} other${fp.others > 1 ? 's' : ''} in ${n.name}` })
        if (fp.list.length > limit) {
          const left = fp.list.length - limit
          kids.children.push({ type: 'more', key: `${id}|more`, nodeId: id, search: isForced, label: isForced ? `${left} more matches. Refine the search` : `Show ${Math.min(PAGE, left)} more (${left} hidden)` })
        }
      }
      row.children.push(kids)
    }
    return row
  }
  return tree.rootId ? nodeRow(tree.rootId, 0) : null
}

/** Departments the Filter panel can narrow to (the direct children of the organization that are departments). */
export const departmentsOf = (tree) => (tree.rootId ? tree.byId[tree.rootId].kids.map(k => tree.byId[k]).filter(n => n.kind === 'department').sort(cmpName) : [])

/** Hidden items that exist (for the eye button's count): folders, groups and pages the person hid, as the keys saved. */
export const hiddenCount = (ctx) => ctx.hidden.size

/** Is the tree worth drawing? One workspace and no department is the plain install: it keeps today's flat menu. */
export function isTrivial(tree) {
  const all = Object.values(tree.byId)
  return all.filter(n => n.kind === 'workspace').length <= 1 && !all.some(n => n.kind === 'department')
}
