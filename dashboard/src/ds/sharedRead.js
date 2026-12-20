// One read for two readers: the same URL asked by two components at the same moment (a hub headline and the tab body below it)
// is ONE request while it is in flight. Nothing is kept once it settles, success or failure: scope, workspace and the signed-in
// user travel as request headers, so a kept answer could belong to another principal. The key also carries the scope epoch, the
// workspace, the scope and a hash of the auth identity as defence in depth, and the whole table is cleared on a scope or workspace
// change, sign-out and sign-in (api.js). Pure of React; `fetcher` is injected in tests.
const pending = new Map()

export function sharedJson(url, fetcher, context = '') {
  const key = `${context}\n${url}`
  const hit = pending.get(key)
  if (hit) return hit
  let p
  try { p = Promise.resolve(fetcher(url)) } catch (e) { p = Promise.reject(e) }
  pending.set(key, p)
  const done = () => { if (pending.get(key) === p) pending.delete(key) }
  p.then(done, done)
  return p
}

export const clearSharedReads = () => pending.clear()
export const pendingSharedReads = () => pending.size

// FNV-1a: a short, non-reversible stand-in for the auth identity (the token itself is never part of a key).
const fnv = (s) => { let h = 0x811c9dc5; for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 0x01000193) >>> 0 } return h.toString(16) }

/** The part of a key that says who is asking and where: {epoch, workspace, scope, token}. */
export const contextKey = ({ epoch = 0, workspace = '', scope = '', token = '' } = {}) => `${epoch}|${workspace || ''}|${scope || ''}|${token ? fnv(String(token)) : ''}`

/** An ISO start time `hours` back, rounded down to the hour so two readers that ask "the last N hours" build the same URL. */
export const hourAlignedSince = (hours, now = Date.now()) => new Date(Math.floor((now - hours * 3600e3) / 3600e3) * 3600e3).toISOString()
