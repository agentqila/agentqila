/* Running now as a tree (pure, no React). The groups of ds/runningGroups.js become nested nodes: every run sits under its own
   parent at every depth, down to MAX_CHAIN levels (deeper runs are counted as "n more" under the last shown parent, never hidden
   silently). Each parent folds; the fold state is the viewer's choice per run id, remembered per user and workspace, else a
   default (collapsed when more than FOLD_DEFAULT_MAX direct children). Search filters runs by name, agent type, task title,
   client, model and run id prefix; a match keeps and opens every ancestor. A hidden parent (outside the viewer's workspace) is a
   node with no id, no link and an opaque key, and is never matched by its id. Nothing about an estimate is computed here: the
   soonest finish is the smallest existing estimate, shown with the existing chip wording. */

import { MAX_CHAIN, DASH, headerModel, labelOf, shortId } from './runningGroups.js'
import { etaModel, spreadOf } from './eta.js'

export const FOLD_PREFIX = 'cc.runningNow.v2'
export const FOLD_MAX = 300            // remembered fold choices kept per viewer and workspace (newest kept)
export const FOLD_DEFAULT_MAX = 3      // a parent with more direct children than this starts collapsed

const isNum = v => typeof v === 'number' && Number.isFinite(v)
const domSafe = s => String(s).replace(/[^A-Za-z0-9_-]/g, '_')

function node(item, key, depth, extra = {}) {
  return { key, id: item ? item.id : '', item, depth, children: [], more: 0, total: 0, kind: item ? (depth ? 'sub-agent' : 'session') : 'reference', short: item ? shortId(item.id) : '', domId: 'rn-' + domSafe(key), ...extra }
}

/** One group of runningGroups.group() as a tree. */
function treeOf(g, maxDepth) {
  const h = headerModel(g, 0)
  const rootItem = g.root.item
  const rootKey = rootItem ? rootItem.id : h.key
  const redacted = !rootItem && h.kind === 'redacted'
  const root = rootItem ? node(rootItem, rootKey, 0) : node(null, rootKey, 0, {
    kind: h.kind, id: redacted ? '' : g.root.id, short: redacted ? '' : h.short || '', href: redacted ? null : h.href, label: h.label, client: redacted ? '' : g.root.client,
  })
  if (rootItem && (rootItem.parent || rootItem.hidden)) root.kind = 'sub-agent'
  const members = g.children
  const ids = new Set(members.map(m => m.id))
  const kidsOf = new Map()
  const push = (k, m) => { if (!kidsOf.has(k)) kidsOf.set(k, []); kidsOf.get(k).push(m) }
  for (const m of members) push(m.parent && m.parent !== m.id && ids.has(m.parent) ? m.parent : rootKey, m)
  const seen = new Set(rootItem ? [rootItem.id] : [])
  const countBelow = (start) => {          // runs under a cut, iterative so a deep chain cannot blow the stack
    let n = 0
    const stack = [start]
    while (stack.length) {
      const m = stack.pop()
      if (seen.has(m.id)) continue
      seen.add(m.id); n += 1
      for (const k of kidsOf.get(m.id) || []) stack.push(k)
    }
    return n
  }
  const grow = (parent, kids) => {
    for (const m of kids) {
      if (seen.has(m.id)) continue
      if (parent.depth + 1 > maxDepth) { parent.more += countBelow(m); continue }
      seen.add(m.id)
      const n = node(m, m.id, parent.depth + 1)
      parent.children.push(n)
      grow(n, kidsOf.get(m.id) || [])
    }
  }
  grow(root, kidsOf.get(rootKey) || [])
  for (const m of members) if (!seen.has(m.id)) grow(root, [m])     // a loop in the parents: shown under the root, once
  const tally = n => { n.total = n.more + n.children.reduce((s, c) => s + 1 + tally(c), 0); return n.total }
  tally(root)
  return root
}

/** The forest of trees, in the order of the groups (newest activity first). */
export const buildForest = (groups, { maxDepth = MAX_CHAIN } = {}) => (Array.isArray(groups) ? groups : []).map(g => treeOf(g, maxDepth))

const walk = (forest, fn) => { const st = [...forest]; while (st.length) { const n = st.pop(); fn(n); st.push(...n.children) } }

/** The default fold of a node: null for a leaf (no fold), else open unless it has more than FOLD_DEFAULT_MAX direct children. */
export const defaultOpen = n => (n.children.length || n.more ? n.children.length <= FOLD_DEFAULT_MAX : null)

/** Open or not: a search auto-expand, else the saved choice, else the default. */
export function isOpen(n, saved, autoOpen) {
  if (autoOpen && autoOpen.has(n.key)) return true
  if (saved && typeof saved[n.key] === 'boolean') return saved[n.key]
  return defaultOpen(n) === true
}

/** The keys of every node that folds. */
export function parentIds(forest) {
  const out = []
  walk(forest, n => { if (n.children.length || n.more) out.push(n.key) })
  return out
}

/** Expand all / Collapse all: every fold of every level set, other saved choices kept. */
export function setAll(forest, open, saved) {
  const out = { ...(saved || {}) }
  for (const k of parentIds(forest)) { delete out[k]; out[k] = !!open }
  return out
}

/** One fold choice saved, moved to the newest position (so the storage cap drops the oldest). */
export function setOne(saved, key, open) {
  const out = { ...(saved || {}) }
  delete out[key]; out[key] = !!open
  return out
}

const norm = q => (typeof q === 'string' ? q.trim().toLowerCase() : '')

function hits(n, q) {
  if (n.kind === 'redacted') return false
  const it = n.item
  const text = it ? [it.title, it.agentType, it.client, it.model, labelOf(it)] : [n.client]
  if (text.some(t => t && t.toLowerCase().includes(q))) return true
  return !!n.id && n.id.toLowerCase().startsWith(q)
}

/** { active, q, matched (run ids), show (node keys kept), autoOpen (node keys opened), matches, total }. */
export function search(forest, query) {
  const q = norm(query)
  let total = 0
  walk(forest, n => { if (n.item) total += 1 })
  const res = { active: !!q, q, matched: new Set(), show: new Set(), autoOpen: new Set(), matches: 0, total }
  if (!q) return res
  const visit = (n, path) => {
    const self = hits(n, q)
    if (self && n.item) { res.matched.add(n.id); res.matches += 1 }
    let below = false
    for (const c of n.children) if (visit(c, [...path, n])) below = true
    if (below) res.autoOpen.add(n.key)
    if (self || below) { res.show.add(n.key); for (const p of path) res.show.add(p.key) }
    return self || below
  }
  for (const r of forest) visit(r, [])
  return res
}

/** [{text, mark}] parts of a text for one query, case-insensitive, every occurrence. */
export function highlight(text, query) {
  const s = typeof text === 'string' ? text : ''
  if (!s) return []
  const q = norm(query)
  if (!q) return [{ text: s, mark: false }]
  const low = s.toLowerCase(), out = []
  let i = 0
  for (let j = low.indexOf(q); j !== -1; j = low.indexOf(q, i)) {
    if (j > i) out.push({ text: s.slice(i, j), mark: false })
    out.push({ text: s.slice(j, j + q.length), mark: true })
    i = j + q.length
  }
  if (i < s.length) out.push({ text: s.slice(i), mark: false })
  return out
}

/** '42 s', '12 min', '1 h 5 min'; the dash when unknown. */
export function durText(ms) {
  if (!isNum(ms)) return DASH
  const s = Math.max(0, Math.floor(ms / 1000))
  if (s < 60) return `${s} s`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m} min`
  const h = Math.floor(m / 60), r = m % 60
  return r ? `${h} h ${r} min` : `${h} h`
}

/** A parent at a glance: { count, countText, runningText, soonestText }. Running = since the earliest known start of the node and
 *  its descendants; soonest = the smallest live estimate ('estimate' state) of a descendant, in the chip's own words. */
export function summaryOf(n, nowMs) {
  let start = n.item && isNum(n.item.startedMs) ? n.item.startedMs : null
  let best = null
  const st = [...n.children]
  while (st.length) {
    const c = st.pop()
    st.push(...c.children)
    const it = c.item
    if (isNum(it.startedMs) && (start == null || it.startedMs < start)) start = it.startedMs
    const e = it.eta
    if (e && e.state === 'estimate' && isNum(e.p50_s) && spreadOf(e).verdict === 'ok' && (!best || e.p50_s < best.p50_s)) best = e
  }
  const m = best ? etaModel(best) : null
  return {
    count: n.total, countText: `${n.total} ${n.total === 1 ? 'sub-agent' : 'sub-agents'}`,
    runningText: start == null || !isNum(nowMs) ? DASH : durText(nowMs - start),
    sinceText: start == null || !isNum(nowMs) ? DASH : durText(nowMs - start),   // the same figure, labelled "since start" (wall time)
    soonestText: m ? `${m.label} est.` : DASH,
  }
}

/** The row's progress: elapsed active time against elapsed plus the existing estimate's middle; null without a live, trusted
 *  estimate (spreadOf verdict 'ok'). */
export function progressOf(e) {
  if (!e || e.state !== 'estimate' || !isNum(e.p50_s) || !isNum(e.elapsed_active_s) || spreadOf(e).verdict !== 'ok') return null
  const done = Math.max(0, e.elapsed_active_s), whole = done + Math.max(0, e.p50_s)
  return whole > 0 ? Math.min(1, done / whole) : null
}

export const showingText = (shown, total) => `Showing ${shown} of ${total} ${total === 1 ? 'run' : 'runs'}`
export const noMatchText = q => `No running run matches "${q}"`

export const foldKey = (userId, workspaceId) =>
  `${FOLD_PREFIX}:${encodeURIComponent(String(userId || 'local'))}:${encodeURIComponent(String(workspaceId || 'default'))}`

/** Saved fold choices {key: boolean}; {} when none, unreadable or malformed. */
export function readFolds(storage, key) {
  try {
    const raw = storage && storage.getItem(key)
    if (!raw) return {}
    const v = JSON.parse(raw)
    if (!v || typeof v !== 'object' || Array.isArray(v)) return {}
    const out = {}
    for (const [k, b] of Object.entries(v)) if (typeof b === 'boolean') out[k] = b
    return out
  } catch { return {} }
}

/** Save fold choices, the newest FOLD_MAX kept; false when storage is unusable. */
export function writeFolds(storage, key, folds) {
  try {
    if (!storage) return false
    const entries = Object.entries(folds || {}).filter(([, b]) => typeof b === 'boolean').slice(-FOLD_MAX)
    storage.setItem(key, JSON.stringify(Object.fromEntries(entries)))
    return true
  } catch { return false }
}
