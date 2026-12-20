// Server-side workflow state of Needs-attention findings (docs/findings-state.md).
// Item identity: `${detector}:${entityKey}` with an opaque `evidence` string (the attention-p0 item shape).
// The server (GET /api/findings/state, POST /api/findings/{key}/action) is authoritative when it answers; when it is
// unavailable (old core, no database, 503) the caller keeps its own browser state and shows LOCAL_NOTE.

export const MAX_KEYS = 200
export const LOCAL_NOTE = 'Saved on this browser only'
export const STATUS_WORD = { open: 'Open', acknowledged: 'Acknowledged', snoozed: 'Snoozed', fixed: 'Fixed', dismissed: 'Dismissed' }
// detector: the entity charset without ':' (attention-p0 itemId keeps case, '_' and '.'); entity: [A-Za-z0-9._:@-]
const KEY_RE = /^[A-Za-z0-9._@-]{1,64}:[A-Za-z0-9._:@-]+$/

export const validKey = k => typeof k === 'string' && k.length <= 256 && KEY_RE.test(k)

// items: [{id, evidence}] -> the state URL (valid keys only, at most MAX_KEYS), or null when there is nothing to ask.
export function stateUrl(items) {
  const list = (Array.isArray(items) ? items : []).filter(i => i && validKey(i.id)).slice(0, MAX_KEYS)
  if (!list.length) return null
  const ev = list.map(i => `&ev=${encodeURIComponent(String(i.evidence ?? '').slice(0, 256))}`).join('')
  return `/api/findings/state?keys=${list.map(i => encodeURIComponent(i.id)).join(',')}${ev}`
}

export const actionUrl = key => `/api/findings/${encodeURIComponent(key)}/action`
export const historyUrl = key => `/api/findings/${encodeURIComponent(key)}/history`

// Body of an action: only the fields the server reads.
export function actionBody(action, { reason, until, owner, evidence, version } = {}) {
  const b = { action, evidence: String(evidence ?? '').slice(0, 256) }
  if (action === 'fix' || action === 'dismiss') b.reason = String(reason ?? '')
  if (action === 'snooze') b.until = Math.floor(Number(until))
  if (owner !== undefined) b.owner = String(owner)
  if (Number.isInteger(version)) b.expected_version = version
  return b
}

// A server response -> {source: 'server'|'local', states, badKeys}. Anything but a 200 with available !== false is
// 'local'. badKeys: keys the server skipped (their items keep local state).
export async function readStates(fetcher, items) {
  const url = stateUrl(items)
  if (!url) return { source: 'server', states: {}, badKeys: [] }
  try {
    const res = await fetcher(url)
    if (!res || res.status !== 200) return { source: 'local', states: {} }
    const body = await res.json()
    if (!body || body.available === false || typeof body.states !== 'object') return { source: 'local', states: {} }
    return { source: 'server', states: body.states || {}, badKeys: Array.isArray(body.bad_keys) ? body.bad_keys : [] }
  } catch { return { source: 'local', states: {} } }
}

// POST an action. -> {ok, state?, error?, local?}: local === true means the server cannot keep it (fall back).
export async function sendAction(fetcher, key, action, opts = {}) {
  if (!validKey(key)) return { ok: false, error: 'bad_key' }
  try {
    const res = await fetcher(actionUrl(key), {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(actionBody(action, opts)),
    })
    const body = await res.json().catch(() => ({}))
    if (res.status === 200) return { ok: true, state: body }
    if (res.status === 503 || (res.status === 404 && body?.available === false)) return { ok: false, local: true, error: body?.error || 'unavailable' }
    return { ok: false, error: body?.error || `http_${res.status}` }
  } catch { return { ok: false, local: true, error: 'unavailable' } }
}

// Server state wins when the server answered for this key; otherwise (server unavailable, or this key skipped or not
// asked) the local state is used, so a local Done is never shown as open.
export function effectiveState(id, server, local, source) {
  if (source === 'server' && server && Object.prototype.hasOwnProperty.call(server, id)) return server[id]
  const l = local?.[id]
  if (!l) return { status: 'open', owner: '', reason: '', until: null, version: 0, local: true }
  const status = l.status === 'done' ? 'fixed' : l.status
  return { status, owner: '', reason: '', until: l.until ?? null, version: 0, local: true }
}

// Is the item hidden from the open list at `now`?
export function hidden(state, now = Date.now()) {
  if (!state) return false
  if (state.status === 'snoozed') return !(typeof state.until === 'number' && state.until <= now)
  return state.status === 'fixed' || state.status === 'dismissed'
}

// The one-line annotation of a row: status word, owner, reason (fixed text, no markup).
export function rowAnnotation(state) {
  if (!state || state.status === 'open' && !state.owner && !state.reason) return ''
  const parts = []
  if (state.status && state.status !== 'open') parts.push(STATUS_WORD[state.status] || state.status)
  if (state.status === 'open' && state.reason) parts.push(`Reopened: ${state.reason}`)
  if (state.owner) parts.push(`Owner ${state.owner}`)
  if (state.status !== 'open' && state.reason) parts.push(state.reason)
  return parts.join(' · ')
}

// The scope a result belongs to: workspace and viewer. A result of another scope is never shown.
export const scopeKey = (ws, who) => `${ws ?? ''}|${who ?? ''}`
// The view of a stored result for the current scope: a mismatched scope reads as loading (no old states shown).
export const viewFor = (res, key) => (res && res.key === key ? res : { key, source: 'loading', states: {}, badKeys: [] })
// May a response land? Only the latest request does (a slow one for an old scope or list is dropped).
export const isCurrent = (reqId, latestId) => reqId === latestId
