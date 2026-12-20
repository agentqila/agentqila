// The person's sidebar choices (stars, hidden items, custom order, recents): `scope_prefs`, versioned. Contract with the server
// (docs/superpowers/specs/2026-11-25-scope-tree-sidebar.md): GET/PUT /api/account/scope-prefs. The RULES (cap of 8 stars, unknown
// ids dropped, size limits) are the server's (Rust); this file only moves the document: localStorage `cc.scope-prefs` is the
// first-paint cache, the account is the source of truth. Until the routes exist (404) or when the network fails, everything
// degrades QUIETLY to the cache: no error is ever shown for it.
//
//   scope_prefs = { v: 1, stars: [id], hidden: [key], order: { <parentId>: [id] }, page_order: { <group>: [name] }, recent: [id] }

export const SCOPE_PREFS_KEY = 'cc.scope-prefs'
export const SAVE_DELAY_MS = 400
export const MAX_STARS = 8
export const MAX_RECENT = 5

export const emptyScopePrefs = () => ({ v: 1, stars: [], hidden: [], order: {}, page_order: {}, recent: [] })

const strs = (a, cap) => (Array.isArray(a) ? a.filter(x => typeof x === 'string' && x && x.length <= 200).slice(0, cap) : [])
const lists = (o, cap) => {
  const out = {}
  if (!o || typeof o !== 'object' || Array.isArray(o)) return out
  for (const k of Object.keys(o).slice(0, cap)) if (k.length <= 200) { const l = strs(o[k], 500); if (l.length) out[k] = l }
  return out
}

/** Whatever was stored or answered -> a well-formed document (client-side shape guard only; the server normalizes for real). */
export function cleanScopePrefs(doc) {
  if (!doc || typeof doc !== 'object' || doc.v !== 1) return emptyScopePrefs()
  return { v: 1, stars: [...new Set(strs(doc.stars, MAX_STARS))], hidden: [...new Set(strs(doc.hidden, 500))],
    order: lists(doc.order, 200), page_order: lists(doc.page_order, 50), recent: [...new Set(strs(doc.recent, MAX_RECENT))] }
}

const defaultStorage = () => { try { return typeof localStorage !== 'undefined' ? localStorage : null } catch { return null } }

/** The default transport: the dashboard's own API client. Any failure (404 before the routes exist, network, signed out) is `null`. */
export function apiTransport() {
  const call = async (path, options) => {
    try {
      const { apiFetch } = await import('../api.js')
      const res = await apiFetch(path, { keepSession: true, ...options })
      if (!res || !res.ok) return null
      return await res.json()
    } catch { return null }
  }
  return {
    get: () => call('/api/account/scope-prefs'),
    put: (doc) => call('/api/account/scope-prefs', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(doc) }),
  }
}

/** One store: `cached()` (sync, first paint), `load()` (cache, then the account), `save(doc)` (cache now, the account after the delay). */
export function createScopePrefs({ storage, transport, setTimer = setTimeout, clearTimer = clearTimeout, delay = SAVE_DELAY_MS } = {}) {
  const st = () => (storage === undefined ? defaultStorage() : storage)
  const tr = () => transport || apiTransport()
  let timer = null
  let pending = null
  let gone = false   // the server has no such route (or refused): stop asking this session
  const writeCache = (doc) => { try { const s = st(); if (s) s.setItem(SCOPE_PREFS_KEY, JSON.stringify(doc)) } catch { /* blocked storage: the choice lasts for the page */ } }
  const cached = () => {
    try { const s = st(); const raw = s && s.getItem(SCOPE_PREFS_KEY); return raw ? cleanScopePrefs(JSON.parse(raw)) : emptyScopePrefs() } catch { return emptyScopePrefs() }
  }
  const flush = async () => {
    if (timer !== null) { clearTimer(timer); timer = null }
    const doc = pending
    pending = null
    if (!doc || gone) return null
    const body = await tr().put(doc)
    if (body === null) { gone = true; return null }
    return cleanScopePrefs(body)
  }
  return {
    cached,
    /** The account's document when it answers (and is then cached), else what the cache holds. Never rejects. */
    async load() {
      if (gone) return cached()
      const body = await tr().get()
      if (body === null) { gone = true; return cached() }
      const doc = cleanScopePrefs(body)
      writeCache(doc)
      return doc
    },
    save(doc) {
      const clean = cleanScopePrefs(doc)
      writeCache(clean)
      pending = clean
      if (timer !== null) clearTimer(timer)
      timer = setTimer(() => { timer = null; flush() }, delay)
    },
    flush,
    get unavailable() { return gone },
  }
}

const shared = createScopePrefs()
export const cachedScopePrefs = () => shared.cached()
export const loadScopePrefs = () => shared.load()
export const saveScopePrefs = (doc) => shared.save(doc)
export const flushScopePrefs = () => shared.flush()
