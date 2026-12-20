// The Catalog Explorer's pure logic (slice 3 spec 6.3): the tree index, the flat rows a TreeView renders, the
// client-side filter, the keyboard rule, the tabs of each page kind and the explorer URLs. Every function is total:
// malformed input gives an empty or neutral answer, never an exception. Nothing here decides access: the rows are the
// nodes the server's tree answer (Rust) returned and the assets of schemas the server listed.

// Asset kind labels (spec section 4); an unknown kind (an R1 row) shows as stored.
export const ASSET_KIND_LABELS = {
  agent: 'Agent', mcp_server: 'MCP server', tool: 'Tool', prompt: 'Prompt', skill: 'Skill',
  context_pack: 'Context pack', policy: 'Policy', dataset: 'Dataset', a2ui_catalog: 'A2UI catalog',
}

// Asset kinds whose page has a Usage tab in shared mode (slice 2's tool access counts).
const USAGE_KINDS = new Set(['tool', 'mcp_server'])

function str(v) {
  return typeof v === 'string' ? v : ''
}

function toSet(v) {
  if (v instanceof Set) return v
  return new Set(Array.isArray(v) ? v.filter(x => typeof x === 'string') : [])
}

function own(obj, key) {
  if (typeof key !== 'string' || !obj || typeof obj !== 'object') return undefined
  return Object.prototype.hasOwnProperty.call(obj, key) ? obj[key] : undefined
}

// {byId, children, roots} from the tree answer's nodes ([{id, name, kind, parent, ...}]). A row whose parent is not
// among the nodes (or that has no id) is ignored, with everything below it; order within a parent is the answer's.
export function buildIndex(nodes) {
  const list = Array.isArray(nodes) ? nodes.filter(n => n && typeof n === 'object' && str(n.id)) : []
  const all = new Map()
  for (const n of list) if (!all.has(n.id)) all.set(n.id, n)
  const byId = new Map()
  const children = new Map()
  const roots = []
  // Walk from the roots so an orphan (or a cycle, which never reaches a root) is left out.
  const kids = new Map()
  for (const n of all.values()) {
    const p = n.parent == null || n.parent === '' ? null : n.parent
    if (p === null) roots.push(n.id)
    else if (all.has(p) && p !== n.id) {
      if (!kids.has(p)) kids.set(p, [])
      kids.get(p).push(n.id)
    }
  }
  const stack = [...roots].reverse()
  while (stack.length) {
    const id = stack.pop()
    if (byId.has(id)) continue
    byId.set(id, all.get(id))
    const c = (kids.get(id) || []).filter(k => !byId.has(k))
    children.set(id, c)
    for (let i = c.length - 1; i >= 0; i--) stack.push(c[i])
  }
  return { byId, children, roots }
}

function validIndex(index) {
  return index && index.byId instanceof Map && index.children instanceof Map && Array.isArray(index.roots)
}

// The label of a tree node kind (D2: "Schema" in both modes; the organization is "Catalogs" locally and "Workspace
// catalogs" in a workspace, spec 6.2) or of an asset kind (section 4).
export function kindLabel(kind, opts) {
  const { inWorkspace = false } = opts || {}
  if (kind === 'org') return inWorkspace ? 'Workspace catalogs' : 'Catalogs'
  if (kind === 'catalog') return 'Catalog'
  if (kind === 'namespace') return 'Schema'
  if (kind === 'asset') return 'Asset'
  const label = own(ASSET_KIND_LABELS, kind)
  return label || str(kind)
}

function assetList(assets, schemaId) {
  const a = own(assets, schemaId)
  return Array.isArray(a) ? a.filter(x => x && typeof x === 'object' && str(x.id)) : null
}

// The flat rows to render, depth first in the answer's order: {id, name, kind, assetKind, parent, depth,
// hasChildren, expanded, match, onPath, pathOnly, item}. `expanded`: the ids open (Set or array); when not given,
// the first-paint state: the roots and the selected node's path (`selectedPath`, ids from the root) are open and
// every other catalog collapsed. `assets`: {<schema id>: [asset]} for the schemas loaded so far; an expanded schema
// lists its assets. With a `query` (case-insensitive substring of the loaded names): the matches and their ancestors
// only, every ancestor of a match expanded.
export function visibleRows(index, opts) {
  const { expanded, assets, query, selectedPath } = opts || {}
  if (!validIndex(index)) return []
  const path = toSet(selectedPath)
  const open = expanded == null ? new Set([...index.roots, ...path]) : toSet(expanded)
  const q = str(query).trim().toLowerCase()
  const rows = []

  const nodeRow = (n, depth, isOpen, match) => {
    const kids = index.children.get(n.id) || []
    const loaded = n.kind === 'namespace' ? assetList(assets, n.id) : null
    const hasChildren = n.kind === 'namespace' ? (loaded === null || loaded.length > 0) : kids.length > 0
    return {
      id: n.id, name: str(n.name) || n.id, kind: str(n.kind), assetKind: null, parent: n.parent || null, depth,
      hasChildren, expanded: hasChildren && isOpen, match, onPath: path.has(n.id), pathOnly: !n.privilege, item: n,
    }
  }
  const assetRow = (a, schemaId, depth, match) => ({
    id: a.id, name: str(a.name) || a.id, kind: 'asset', assetKind: str(a.kind), parent: schemaId, depth,
    hasChildren: false, expanded: false, match, onPath: path.has(a.id), pathOnly: false, item: a,
  })

  if (!q) {
    const walk = (id, depth) => {
      const n = index.byId.get(id)
      if (!n) return
      const isOpen = open.has(id)
      const row = nodeRow(n, depth, isOpen, false)
      rows.push(row)
      if (!row.expanded) return
      for (const c of index.children.get(id) || []) walk(c, depth + 1)
      if (n.kind === 'namespace') for (const a of assetList(assets, id) || []) rows.push(assetRow(a, id, depth + 1, false))
    }
    for (const r of index.roots) walk(r, 0)
    return rows
  }

  // Which nodes match, and which nodes lead to a match (theirs or a loaded asset's).
  const hit = s => str(s).toLowerCase().includes(q)
  const keep = new Set()
  const matched = new Set()
  const assetHits = new Map()
  const mark = id => {
    let cur = id
    let guard = 0
    while (cur && !keep.has(cur) && guard++ < 64) {
      keep.add(cur)
      const n = index.byId.get(cur)
      cur = n && n.parent ? n.parent : null
    }
  }
  for (const [id, n] of index.byId) {
    if (hit(n.name)) { matched.add(id); mark(id) }
    if (n.kind === 'namespace') {
      const hits = (assetList(assets, id) || []).filter(a => hit(a.name))
      if (hits.length) { assetHits.set(id, hits); mark(id) }
    }
  }
  const walk = (id, depth) => {
    const n = index.byId.get(id)
    if (!n || !keep.has(id)) return
    const kids = (index.children.get(id) || []).filter(c => keep.has(c))
    const hits = assetHits.get(id) || []
    const leads = kids.length > 0 || hits.length > 0
    const row = nodeRow(n, depth, leads, matched.has(id))
    if (leads) row.expanded = true
    rows.push(row)
    for (const c of kids) walk(c, depth + 1)
    for (const a of hits) rows.push(assetRow(a, id, depth + 1, true))
  }
  for (const r of index.roots) walk(r, 0)
  return rows
}

// The ids to expand (root first) so that `id`, a node or a loaded asset, is visible; [] when it is unknown.
export function expandForPath(index, id, assetsBySchema) {
  if (!validIndex(index) || !str(id)) return []
  let start = null
  if (index.byId.has(id)) {
    start = index.byId.get(id).parent || null
  } else if (assetsBySchema && typeof assetsBySchema === 'object') {
    for (const schemaId of Object.keys(assetsBySchema)) {
      if ((assetList(assetsBySchema, schemaId) || []).some(a => a.id === id)) { start = schemaId; break }
    }
    if (!start || !index.byId.has(start)) return []
  } else {
    return []
  }
  const out = []
  let cur = start
  while (cur && index.byId.has(cur) && out.length < 64 && !out.includes(cur)) {
    out.unshift(cur)
    cur = index.byId.get(cur).parent || null
  }
  return out
}

const NONE = Object.freeze({ select: null, toggle: null, open: null })

// The keyboard rule of the tree (spec 6.3): Up / Down move, Right expands or enters the first child, Left collapses
// or goes to the parent, Enter opens, Home / End. Answers {select, toggle, open}: the id to select, to expand or
// collapse, to open (navigate to); null for "no change".
export function treeKey(rows, currentId, key) {
  const list = Array.isArray(rows) ? rows.filter(r => r && typeof r === 'object' && str(r.id)) : []
  if (!list.length) return NONE
  const i = list.findIndex(r => r.id === currentId)
  const move = j => (j >= 0 && j < list.length && j !== i ? { ...NONE, select: list[j].id } : NONE)
  if (i < 0) {
    // Nothing selected (or the selection is no longer shown): any movement starts at an end.
    if (key === 'End' || key === 'ArrowUp') return { ...NONE, select: list[list.length - 1].id }
    if (['ArrowDown', 'Home', 'ArrowRight', 'ArrowLeft'].includes(key)) return { ...NONE, select: list[0].id }
    return NONE
  }
  const cur = list[i]
  const depth = Number.isFinite(cur.depth) ? cur.depth : 0
  switch (key) {
    case 'ArrowDown': return move(i + 1)
    case 'ArrowUp': return move(i - 1)
    case 'Home': return move(0)
    case 'End': return move(list.length - 1)
    case 'Enter': return { ...NONE, open: cur.id }
    case 'ArrowRight': {
      if (!cur.hasChildren) return NONE
      if (!cur.expanded) return { ...NONE, toggle: cur.id }
      const next = list[i + 1]
      return next && next.depth === depth + 1 ? { ...NONE, select: next.id } : NONE
    }
    case 'ArrowLeft': {
      if (cur.hasChildren && cur.expanded) return { ...NONE, toggle: cur.id }
      for (let j = i - 1; j >= 0; j--) {
        if ((Number.isFinite(list[j].depth) ? list[j].depth : 0) < depth) return { ...NONE, select: list[j].id }
      }
      return NONE
    }
    default: return NONE
  }
}

// The page kind of an id from its prefix: org_, cat_, ns_, asset_; null for anything else.
export function kindOfId(id) {
  const s = str(id)
  if (s.startsWith('org_')) return 'org'
  if (s.startsWith('cat_')) return 'catalog'
  if (s.startsWith('ns_')) return 'namespace'
  if (s.startsWith('asset_')) return 'asset'
  return null
}

// The tab ids of a page (spec 6.2), the default first; [] for an unknown kind.
export function tabsFor(kind, opts) {
  const { canManage = false, mode, assetKind } = opts || {}
  const perms = canManage === true ? ['permissions'] : []
  if (kind === 'org') return ['catalogs']
  if (kind === 'catalog') return ['schemas', 'overview', ...perms]
  if (kind === 'namespace') return ['assets', 'overview', ...perms]
  if (kind === 'asset') {
    const usage = mode === 'shared' && USAGE_KINDS.has(assetKind) ? ['usage'] : []
    return ['overview', ...usage, 'policy', ...perms]
  }
  return []
}

// The tab ids a page shows for its detail answer: every tab of tabsFor when the node is readable (and always on the
// organization page); on a schema that is not readable, only `assets` when the API listed the assets the principal's
// own asset grants open (contract 5, A4), else none.
export function pageTabs(kind, readable, assets, opts) {
  if (kind === 'org' || readable === true) return tabsFor(kind, opts)
  if (kind === 'namespace' && Array.isArray(assets) && assets.length > 0) return ['assets']
  return []
}

// The default tab of a page kind (the first of tabsFor), or null.
export function defaultTab(kind) {
  return tabsFor(kind)[0] || null
}

// The tab to render: `tab` when the page has it, else its default (an unknown tab renders the default, no redirect).
export function resolveTab(tabs, tab) {
  const list = Array.isArray(tabs) ? tabs : []
  return list.includes(tab) ? tab : (list[0] || null)
}

// `<base>/<id>[/<tab>]` (base `/context-catalog` or `/w/<ws>/context-catalog`); no tab segment for the id's default tab; the base
// alone for no id.
export function explorerPath(base, id, tab) {
  const b = str(base).replace(/\/+$/, '') || '/context-catalog'
  const i = str(id)
  if (!i || i.includes('/')) return b
  const t = str(tab)
  if (!t || t.includes('/') || t === defaultTab(kindOfId(i))) return `${b}/${i}`
  return `${b}/${i}/${t}`
}

// The query string of GET /api/catalog/search (`q=…[&kind=…]`), or null until the trimmed query has 2 characters;
// the query is trimmed and cut to 64 characters (the server's limits).
export function searchRequest(q, kind) {
  const chars = Array.from(str(q).trim())
  if (chars.length < 2) return null
  const text = chars.slice(0, 64).join('').trim()
  if (Array.from(text).length < 2) return null
  const params = new URLSearchParams({ q: text })
  const k = str(kind).trim()
  if (k) params.set('kind', k)
  return params.toString()
}

/** The ownership view's "Bound to" rows (S1) from GET /api/catalog/assets/{id}'s `where` block: the workspaces the
 * asset's catalog is bound to that the server let me see, by name, each with its home page link. */
export function whereRows(data) {
  const list = data && Array.isArray(data.where) ? data.where : []
  return list.filter(w => w && typeof w === 'object' && typeof w.workspace_id === 'string' && w.workspace_id)
    .map(w => ({ id: w.workspace_id, name: w.name || w.workspace_id, href: `/account/workspaces/${w.workspace_id}`,
      access_label: w.access === 'read_only' ? 'read only' : 'read and write', archived: w.status === 'archived',
      by: w.bound_by || '—', at: w.bound_at || null }))
    .sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : a.id < b.id ? -1 : 1))
}
