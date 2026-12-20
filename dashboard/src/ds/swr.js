// Stale-while-revalidate for reads (useLoad `swr` option): the last good answer per read, shown at once with an
// "updated N s ago" marker while the read runs again. Pure apart from the clock and the store it is given; in memory
// only (never persisted: a stored answer could outlive a sign-out or a version upgrade).
//
// Tenant safety: the key always carries the workspace and the scope next to the caller's key (which holds the full
// URL, scope parameters included), and the whole store is cleared on a workspace change, a scope change, sign-out, and
// any 401 or 403 (api.js wires those). An answer in flight when the store is cleared is never stored.

/** An answer older than this is not shown at all (a loading state is shown instead): stale data must stay recognisable. */
export const SWR_MAX_AGE_MS = 15 * 60 * 1000

/** The cache key: workspace | scope | the caller's key (the read's URL with its scope parameters). */
export function swrKey(base, ctx = {}) {
  return `${ctx.workspace || '-'}|${ctx.scope || 'org_default'}|${base}`
}

/** "updated just now" / "updated 40 s ago" / "updated 3 min ago" / "updated 2 h ago"; '' without a time. */
export function ageText(ms) {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return ''
  const s = Math.floor(ms / 1000)
  if (s < 5) return 'updated just now'
  if (s < 60) return `updated ${s} s ago`
  const m = Math.floor(s / 60)
  if (m < 60) return `updated ${m} min ago`
  return `updated ${Math.floor(m / 60)} h ago`
}

/** What the marker shows. `at`: when the data was fetched; `revalidating`: a refresh is running; `refreshError`: the
 *  refresh failed (the data is kept, with this note). Returns null when there is nothing to mark (no data). */
export function swrNote({ at, now, revalidating = false, refreshError = '' }) {
  if (typeof at !== 'number') return null
  const age = ageText(now - at)
  if (refreshError) {
    return { kind: 'failed', stale: true, text: `${age}. Refresh failed (${String(refreshError).slice(0, 120)}); showing earlier data.` }
  }
  if (revalidating) return { kind: 'refreshing', stale: true, text: `${age}. Refreshing.` }
  return { kind: 'fresh', stale: false, text: age }
}

/** The older of several reads' times (a page of many reads is as fresh as its stalest); undefined when none has one. */
export function oldestAt(list) {
  const ats = (list || []).map(x => x && x.updatedAt).filter(t => typeof t === 'number')
  return ats.length ? Math.min(...ats) : undefined
}

export function createSwrStore({ now = Date.now, maxAgeMs = SWR_MAX_AGE_MS } = {}) {
  let entries = new Map()
  let inflight = new Map()
  let generation = 0
  return {
    get size() { return entries.size },
    get generation() { return generation },
    /** { data, at } for a key, or null (none, or older than maxAgeMs). */
    get(key) {
      const e = entries.get(key)
      if (!e) return null
      if (now() - e.at > maxAgeMs) { entries.delete(key); return null }
      return e
    },
    set(key, data, gen = generation) {
      if (gen !== generation) return null  // cleared while the read was running: that answer is not stored
      const e = { data, at: now() }
      entries.set(key, e)
      return e
    },
    /** One request per key at a time: `run()` starts it, identical calls share its promise. */
    dedupe(key, run) {
      const hit = inflight.get(key)
      if (hit) return hit
      const p = Promise.resolve().then(run).finally(() => { if (inflight.get(key) === p) inflight.delete(key) })
      inflight.set(key, p)
      return p
    },
    clear() {
      entries = new Map()
      inflight = new Map()
      generation += 1
    },
  }
}

/** The shared store of the page. */
export const swrStore = createSwrStore()
