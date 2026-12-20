// The trail toward the root of an entity: Workspace > Session > Root run > Sub-agent(s) > this run / tool call. Pure.
// ancestryHops builds the hops from run records (id, parent_run_id, session_id, workspace) the page already read
// (GET /api/runs/{id}, delegation); buildTrail turns them into links (ds/entityLinks), redacting hops of another workspace
// and capping the depth.
import { entityLink } from './entityLinks.js'

export const TRAIL_CAP = 8
const MAX_WALK = 64

/** Root-first hops for {kind:'run'|'span', id, run_id?, tool?}; `runs` is {id: run}. A parent not in `runs` ends the walk
    with unknownParent on the top hop (never a guessed root). */
export function ancestryHops(entity, runs = {}) {
  const ent = entity || {}
  const startId = ent.kind === 'span' || ent.kind === 'toolcall' ? ent.run_id : ent.id
  const chain = []
  const seen = new Set()
  let cur = runs[startId] || (startId ? { id: startId } : null)
  while (cur && !seen.has(cur.id) && chain.length < MAX_WALK) {
    seen.add(cur.id)
    chain.unshift(cur)
    if (!cur.parent_run_id) break
    cur = runs[cur.parent_run_id] || null
  }
  const top = chain[0]
  const lost = !!(top && top.parent_run_id && !runs[top.parent_run_id])
  const hops = chain.map((r, i) => ({ kind: i === 0 && !lost ? 'run' : 'subagent', id: r.id, ws: r.workspace || '', ...(r.title ? { label: r.title } : {}) }))
  if (lost && hops[0]) hops[0].unknownParent = true
  if (top && !lost) {
    const pre = []
    if (top.workspace) pre.push({ kind: 'workspace', id: top.workspace, ws: top.workspace })
    if (top.session_id) pre.push({ kind: 'session', id: top.session_id, ws: top.workspace || '' })
    hops.unshift(...pre)
  }
  if (ent.kind === 'span' || ent.kind === 'toolcall') hops.push({ kind: 'span', id: ent.id, ws: (runs[startId] || {}).workspace || '', ...(ent.tool ? { label: ent.tool } : {}) })
  return hops
}

/** {items: [link + {current}], hidden}: root kept, then the last TRAIL_CAP-1 hops; a hop of another workspace is redacted. */
export function buildTrail(hops, { currentWs = '', excluded = null, cap = TRAIL_CAP } = {}) {
  const all = (hops || []).map((h) => {
    const other = h.redacted || (currentWs && h.ws && h.ws !== currentWs && h.kind !== 'workspace')
    const l = entityLink(other ? { kind: h.kind, redacted: true } : h, { currentWs, excluded })
    return { ...l, unknownParent: !!h.unknownParent }
  })
  let items = all, hidden = 0
  if (all.length > cap) { hidden = all.length - cap; items = [all[0], ...all.slice(all.length - (cap - 1))] }
  items = items.map((x, i) => ({ ...x, current: i === items.length - 1 }))
  return { items, hidden }
}

// ---- reading the ancestry (plan s5: cached per run id, 5 min, LRU 500; depth capped) ----
const TTL_MS = 5 * 60 * 1000
const LRU_MAX = 500
export const ancestryCache = new Map()
const norm = (r) => ({ id: String(r.run_id || r.id), parent_run_id: r.parent_run_id || null, session_id: r.session_id || '', workspace: r.workspace_id || r.workspace || '', ...(r.title ? { title: r.title } : {}) })
function cacheGet(id) {
  const e = ancestryCache.get(id)
  if (!e || Date.now() - e.at > TTL_MS) { ancestryCache.delete(id); return null }
  ancestryCache.delete(id); ancestryCache.set(id, e)   // most recently used last
  return e.run
}
function cachePut(run) {
  ancestryCache.set(run.id, { at: Date.now(), run })
  while (ancestryCache.size > LRU_MAX) ancestryCache.delete(ancestryCache.keys().next().value)
}

/** {id: run} for `run` and its parents, read with fetchRun(id) -> {run} (GET /api/runs/{id}). A failed or refused read ends
    the walk (ancestryHops then marks the parent unknown); at most TRAIL_CAP - 1 reads. */
export async function walkAncestry(run, fetchRun) {
  const out = {}
  if (!run) return out
  let cur = norm(run)
  out[cur.id] = cur
  for (let i = 0; i < TRAIL_CAP - 1 && cur.parent_run_id && !out[cur.parent_run_id]; i++) {
    const pid = cur.parent_run_id
    let p = cacheGet(pid)
    if (!p) {
      try { const d = await fetchRun(pid); if (!d || !d.run) break; p = norm(d.run); cachePut(p) } catch { break }
    }
    out[p.id] = p
    cur = p
  }
  return out
}
