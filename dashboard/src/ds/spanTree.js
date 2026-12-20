// Span tree helpers (pure): the hierarchy conversation > run > agent > tool as the Traces picker and the span page show it.
// The server builds the hierarchy (parent_id, depth, path, child_count; GET /api/spans/{id}/tree, built by the Rust core);
// these helpers only lay it out: which rows are visible, how far they are indented, what a key press does, the breadcrumb.
export const MAX_ROWS = 200      // rows on screen at most (the Traces paging cap)
export const MAX_INDENT = 12     // levels indented; deeper ones share the last indent
export const INDENT_PX = 16
export const MODE_KEY = 'cc.spans.view'

// A kind is shown by an icon AND its word, never by colour alone.
const KINDS = {
  conversation: { label: 'Conversation', icon: '◆' },
  run: { label: 'Run', icon: '▶' },
  agent: { label: 'Agent', icon: '●' },
  tool: { label: 'Tool', icon: '■' },
}
export function kindInfo(kind) {
  return KINDS[kind] || { label: kind || 'Span', icon: '○' }
}

export function indent(depth) {
  return Math.max(0, Math.min(depth || 0, MAX_INDENT)) * INDENT_PX
}

/** The tree state from a list of spans (GET /api/spans): the rows are the first level. */
export function fromList(spans) {
  const nodes = {}
  const roots = []
  for (const s of spans || []) {
    const id = s.span_id || s.id
    if (!id) continue
    nodes[id] = {
      id, kind: (s.lineage && s.lineage.kind) || s.kind || '', name: s.name || s.agent_id || id.slice(0, 8),
      childCount: s.child_count || 0, calls: s.call_count == null ? null : s.call_count, parentId: s.parent_id || null,
    }
    roots.push(id)
  }
  return { nodes, roots, kids: {}, more: {} }
}

/** Children read from GET /api/spans/{id}/tree (the answer's `tree` node) put under their parent. Returns a new state. */
export function withChildren(state, treeNode) {
  const nodes = { ...state.nodes }
  const kids = { ...state.kids }
  const more = { ...state.more }
  const walk = n => {
    const prev = nodes[n.span_id] || {}
    const ex = n.extra || {}
    nodes[n.span_id] = {
      ...prev, id: n.span_id, kind: n.kind || prev.kind || '', name: n.name || prev.name || n.span_id.slice(0, 8),
      childCount: n.child_count, calls: ex.call_count == null ? (prev.calls == null ? null : prev.calls) : ex.call_count,
      parentId: n.parent_id || null,
    }
    if (n.children_loaded) {
      kids[n.span_id] = (n.children || []).map(c => c.span_id)
      more[n.span_id] = !!n.has_more
      for (const c of n.children || []) walk(c)
    }
  }
  if (treeNode) walk(treeNode)
  return { ...state, nodes, kids, more }
}

export function toggle(expanded, id) {
  const next = new Set(expanded)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  return next
}

/** The rows on screen, in order: [{ id, depth, node, expanded, hasChildren, loaded, more }], at most `max` of them.
 *  { rows, truncated } where truncated says rows beyond the cap were left out. */
export function flattenVisible(state, expanded, max = MAX_ROWS) {
  const rows = []
  let truncated = false
  const visit = (id, depth, seen) => {
    if (truncated || seen.has(id)) return
    if (rows.length >= max) { truncated = true; return }
    const node = state.nodes[id]
    if (!node) return
    const isOpen = expanded.has(id)
    const hasChildren = (node.childCount || 0) > 0
    rows.push({ id, depth, node, expanded: isOpen && hasChildren, hasChildren, loaded: state.kids[id] !== undefined, more: !!state.more[id] })
    if (isOpen && state.kids[id]) {
      const s2 = new Set(seen).add(id)
      for (const c of state.kids[id]) visit(c, depth + 1, s2)
    }
  }
  for (const r of state.roots) visit(r, 0, new Set())
  return { rows, truncated }
}

/** What a key does on the row at `index`: { type: 'focus'|'expand'|'collapse'|'select', index } or null. */
export function keyAction(rows, index, key) {
  const row = rows[index]
  if (!row) return null
  switch (key) {
    case 'ArrowDown': return index + 1 < rows.length ? { type: 'focus', index: index + 1 } : null
    case 'ArrowUp': return index > 0 ? { type: 'focus', index: index - 1 } : null
    case 'Home': return { type: 'focus', index: 0 }
    case 'End': return { type: 'focus', index: rows.length - 1 }
    case 'ArrowRight':
      if (row.hasChildren && !row.expanded) return { type: 'expand', index }
      if (row.expanded && rows[index + 1] && rows[index + 1].depth > row.depth) return { type: 'focus', index: index + 1 }
      return null
    case 'ArrowLeft': {
      if (row.expanded) return { type: 'collapse', index }
      for (let i = index - 1; i >= 0; i--) if (rows[i].depth < row.depth) return { type: 'focus', index: i }
      return null
    }
    case 'Enter': case ' ': return { type: 'select', index }
    default: return null
  }
}

/** Breadcrumb of a span: its ancestors (root first) then itself. Each crumb { span_id, kind, name, current }. */
export function breadcrumb(span, fallbackId = '') {
  const path = (span && Array.isArray(span.path)) ? span.path : []
  const id = (span && (span.span_id || span.id)) || fallbackId
  const out = path.map(p => ({ span_id: p.span_id, kind: p.kind, name: p.name || p.span_id.slice(0, 8), current: false }))
  if (id) out.push({ span_id: id, kind: (span && span.kind) || '', name: (span && (span.name || span.agent_id)) || id.slice(0, 8), current: true })
  return out
}

/** The remembered view: 'tree' unless 'flat' was chosen. Storage may be blocked. */
export function readMode(storage) {
  try { return storage && storage.getItem(MODE_KEY) === 'flat' ? 'flat' : 'tree' } catch (e) { return 'tree' }
}
export function writeMode(storage, mode) {
  try { if (storage) storage.setItem(MODE_KEY, mode === 'flat' ? 'flat' : 'tree') } catch (e) { /* blocked: not remembered */ }
}
