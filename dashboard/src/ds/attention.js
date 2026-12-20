// Needs-attention list model: ranking and the per-viewer Done / Snooze / Dismiss state.
// Item: {id, severity: 'high'|'medium'|'low', title, owner?, action: {label, to}, detail?, evidence?, detector?, category?}
//   id        `${detector}:${entityKey}`: one concrete thing (an approval request id, a rule id, a run id, or for a window
//             aggregate the scope + window, e.g. 'guard-blocks:ws1:2026-W45'). Never a bare category.
//   evidence  a short stable string of what defines THIS occurrence of the thing (a count, a status). A Done / Dismissed
//             item reopens when it changes; an item without evidence keeps the state it was given.
// State is namespaced by who is looking and where: `cc.attention.v2:<user>:<workspace>`; entries are
// {status, at, evidence, until} (the same fields a server-side workflow store would hold, so the state can move there).
// The v1 key ('cc.attention.v1') was category-level (marking 'pending-approvals' done hid every later approval) and is
// never read, migrated or deleted here: it is ignored.

// Key contract (the server-side findings store): key = detector:entity, entity charset [A-Za-z0-9._:@-] only (no '/', no
// spaces), whole key <= 256 bytes, evidence <= 256 bytes. Anything else is made safe here, stably, so the same thing always
// gets the same key.
export const KEY_MAX = 256
export const EVIDENCE_MAX = 200   // longer evidence is hashed (the server allows 256)
const SAFE = /^[A-Za-z0-9._:@-]+$/

/** A stable 8-hex hash of a string (32-bit djb2 variant). */
export function hash8(s) {
  const str = String(s ?? '')
  let h = 5381
  for (let i = 0; i < str.length; i++) h = ((h * 33) ^ str.charCodeAt(i)) >>> 0
  return h.toString(16).padStart(8, '0')
}

/** An entity part made safe: unchanged when it already fits the charset and `max` length, otherwise a readable prefix of
    safe characters + '.' + 8-hex hash of the original ('.' because '~' is outside the contract's charset). */
export function safeEntity(v, max = 64) {
  const s = String(v ?? '')
  if (s && s.length <= max && SAFE.test(s)) return s
  return `${s.replace(/[^A-Za-z0-9._:@-]+/g, '-').slice(0, Math.min(max, 40))}.${hash8(s)}`
}

/** `${detector}:${entity parts joined by ':'}`, every part made safe; always <= KEY_MAX bytes. */
export const itemId = (detector, ...parts) => [safeEntity(detector, 40), ...parts.map(p => safeEntity(p))].join(':')

/** Evidence capped for storage: hashed when longer than EVIDENCE_MAX. */
export const capEvidence = (v) => { const s = String(v ?? ''); return s.length > EVIDENCE_MAX ? `h:${hash8(s)}:${s.length}` : s }

/** Items of one node qualified by the node id (ids like 'org/cat/ns' hold '/'): same detector, one key per node. */
export const qualifyItems = (items, nodeId) => (Array.isArray(items) ? items : []).map(i => ({
  ...i, detector: i.id, entity: String(nodeId), id: itemId(i.id, nodeId), evidence: capEvidence(i.evidence ?? i.title) }))

/** Does a browser `storage` event concern this viewer's state (another tab changed it)? */
export const storageEventMatches = (e, key) => !!e && (e.key === key || e.key === null)

export const SEVERITY_RANK = { high: 0, medium: 1, low: 2 }
export const SEVERITY_LABEL = { high: 'High', medium: 'Medium', low: 'Low' }
export const SNOOZE_MS = 7 * 24 * 3600e3   // 'Snoozed 7 days'
export const STORAGE_PREFIX = 'cc.attention.v2'
export const LEGACY_KEY = 'cc.attention.v1'   // ignored on purpose

/** The storage key of one viewer in one workspace. Each part is URI-encoded so a ':' in a name cannot make two viewers share a key. */
export const storageKey = (userId, workspaceId) =>
  `${STORAGE_PREFIX}:${encodeURIComponent(String(userId || 'local'))}:${encodeURIComponent(String(workspaceId || 'default'))}`

export function rankItems(items) {
  return (Array.isArray(items) ? items.filter(i => i && i.id) : [])
    .map((i, idx) => ({ i, idx }))
    .sort((a, b) => (SEVERITY_RANK[a.i.severity] ?? 3) - (SEVERITY_RANK[b.i.severity] ?? 3) || a.idx - b.idx)
    .map(x => x.i)
}

const ev = (item) => (item && item.evidence != null ? capEvidence(item.evidence) : '')

/** The state of one item given its stored entry: 'open' | 'done' | 'snoozed' | 'dismissed'.
    Done / Dismissed reopen when the item's evidence differs from the evidence it was closed with; a snooze ends at `until`. */
export function stateOf(item, entry, now = Date.now()) {
  if (!entry || typeof entry !== 'object') return 'open'
  if (entry.status === 'snoozed') return typeof entry.until === 'number' && entry.until > now ? 'snoozed' : 'open'
  if (entry.status === 'done' || entry.status === 'dismissed') {
    if (ev(item) !== (typeof entry.evidence === 'string' ? entry.evidence : '')) return 'open'
    return entry.status
  }
  return 'open'
}

// state: {[id]: {status: 'done'|'dismissed'|'snoozed', at: ms, evidence: string, until?: ms}}
export function visibleItems(items, state, now = Date.now()) {
  const st = state && typeof state === 'object' ? state : {}
  return rankItems(items).filter(i => stateOf(i, st[i.id], now) === 'open')
}

/** The state after acting on `item` ({id, evidence}); 'reopen' removes its entry. */
export function applyAction(state, item, status, now = Date.now()) {
  const id = item && typeof item === 'object' ? item.id : item
  const next = { ...(state && typeof state === 'object' ? state : {}) }
  const base = { at: now, evidence: ev(item) }
  if (status === 'snoozed') next[id] = { status, ...base, until: now + SNOOZE_MS }
  else if (status === 'done' || status === 'dismissed') next[id] = { status, ...base }
  else delete next[id]
  return next
}

export function loadState(storage, key = storageKey()) {
  try {
    const v = JSON.parse(storage.getItem(key) || '{}')
    return v && typeof v === 'object' && !Array.isArray(v) ? v : {}
  } catch { return {} }
}
export function saveState(storage, key, state) {
  try { storage.setItem(key, JSON.stringify(state)); return true } catch { return false }
}

export const TABS = [{ id: 'open', label: 'Open' }, { id: 'done', label: 'Done' }, { id: 'snoozed', label: 'Snoozed' }, { id: 'dismissed', label: 'Dismissed' }]
export const STATE_WORD = { open: 'Open', done: 'Done', snoozed: 'Snoozed 7 days', dismissed: 'Dismissed' }

/** Items split by their state for the tabs: {open, done, snoozed, dismissed}, each ranked.
    A snooze that has run out, and a done / dismissed item whose evidence changed, are open again. */
export function partition(items, state, now = Date.now()) {
  const st = state && typeof state === 'object' ? state : {}
  const out = { open: [], done: [], snoozed: [], dismissed: [] }
  for (const i of rankItems(items)) out[stateOf(i, st[i.id], now)].push(i)
  return out
}

/** What the action of an item looks like to this viewer: 'link' | 'confirm' | 'denied' | 'none'.
    perm names the privilege. */
export function actionKind(item) {
  if (!item || !item.action) return 'none'
  if (item.allowed === false || item.perm) return 'denied'
  return item.confirm ? 'confirm' : 'link'
}
export const denyText = (item) => (item && item.perm ? `Needs ${item.perm} privilege` : (item && item.denyReason) || 'Ask an admin')
