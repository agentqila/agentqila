// Pure helpers of the Connectors page and the Catalog Explorer's mirror badge (C3 R3 Databricks mirror).

export const INTERVAL_RANGE = [60, 86400]
export const DEADLINE_RANGE = [60, 7200]

export const SECRET_REF_HELP = 'Where the server reads the Databricks client secret: env:CC_DBX_<NAME> (an environment variable of the '
  + 'server) or file:<path> inside the directory in CC_CONNECTOR_SECRETS_DIR. The secret itself is never entered here.'

export const DELETE_WARNING = 'Deleting a connector removes the catalog it mirrored (its schemas, assets, labels and the grants '
  + 'derived from Databricks) and its sync history. Anything that used that catalog, such as workspace bindings, stops seeing it. '
  + 'The Databricks side is not touched.'

const STATUSES = ['never', 'ok', 'stale', 'error']

// ok | stale | error | never (anything else reads as never synced).
export function connectorStatus(c) {
  return c && STATUSES.includes(c.status) ? c.status : 'never'
}

function ms(t) {
  if (t instanceof Date) return t.getTime()
  if (typeof t === 'number') return t
  if (typeof t === 'string') return Date.parse(t)
  return NaN
}

// "just now", "5 min ago", "3 h ago", "2 d ago"; "never" without a time.
export function ago(iso, now = Date.now()) {
  const at = ms(iso)
  if (!iso || !Number.isFinite(at)) return 'never'
  const s = Math.max(0, Math.round((ms(now) - at) / 1000))
  if (s < 60) return 'just now'
  if (s < 3600) return `${Math.floor(s / 60)} min ago`
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`
  return `${Math.floor(s / 86400)} d ago`
}

// "2026-10-21 10:05" (UTC as the server sent it); an em dash without a time.
export function stamp(iso) {
  return iso ? String(iso).slice(0, 16).replace('T', ' ') : '—'
}

// "5 min", "2 h", "1 d" for a number of seconds.
export function span(seconds) {
  const s = Number(seconds)
  if (!Number.isFinite(s) || s <= 0) return '—'
  if (s % 86400 === 0) return `${s / 86400} d`
  if (s % 3600 === 0) return `${s / 3600} h`
  if (s % 60 === 0) return `${s / 60} min`
  return `${s} s`
}

// A problem with the Databricks host, or '' (the server checks too).
export function hostProblem(host) {
  const h = String(host || '').trim()
  if (!h) return 'Enter the workspace host'
  if (!/^https:\/\/[^/\s]+\/?$/i.test(h)) return 'The host must be an https:// address with no path, e.g. https://adb-123.azuredatabricks.net'
  return ''
}

// A problem with the secret reference, or ''. Anything that is not a reference is refused so a pasted secret is
// caught before it is sent.
export function secretRefProblem(ref) {
  const r = String(ref || '').trim()
  if (!r) return 'Enter a secret reference'
  if (/^env:CC_DBX_[A-Za-z0-9_]+$/.test(r)) return ''
  if (/^file:\S.*$/.test(r)) return ''
  return 'Use env:CC_DBX_<NAME> or file:<path>; the secret itself is never entered here'
}

// A number field's problem, or '': a whole number within [lo, hi].
export function rangeProblem(label, value, [lo, hi]) {
  const n = Number(value)
  if (String(value).trim() === '' || !Number.isInteger(n) || n < lo || n > hi) return `${label} must be a whole number from ${lo} to ${hi} seconds`
  return ''
}

// What a create form may send: trimmed strings and (when given) integer settings.
export function createBody(v) {
  const body = { name: String(v.name || '').trim(), host: String(v.host || '').trim().replace(/\/$/, ''),
    client_id: String(v.client_id || '').trim(), client_secret_ref: String(v.client_secret_ref || '').trim() }
  if (String(v.sync_interval_s ?? '').trim() !== '') body.sync_interval_s = Number(v.sync_interval_s)
  if (String(v.sync_deadline_s ?? '').trim() !== '') body.sync_deadline_s = Number(v.sync_deadline_s)
  return body
}

// The fields of an edit that differ from the connector (so an untouched form sends nothing).
export function editPatch(c, v) {
  const patch = {}
  if (typeof v.enabled === 'boolean' && v.enabled !== c.enabled) patch.enabled = v.enabled
  for (const k of ['sync_interval_s', 'sync_deadline_s']) {
    const n = Number(v[k])
    if (String(v[k] ?? '').trim() !== '' && n !== c[k]) patch[k] = n
  }
  return patch
}

// "+3 ~1 -0" of a run's added / changed / removed counts for one family (nodes, grants, labels).
export function countText(run, family) {
  const n = k => Number(run && run[`${family}_${k}`]) || 0
  return `+${n('added')} ~${n('changed')} -${n('removed')}`
}

// The run notes ("tags_unavailable=1,unsupported=2") as [{note, count}]: skipped securables and other notes.
export function noteList(notes) {
  if (typeof notes !== 'string' || !notes) return []
  return notes.split(',').map(p => p.trim()).filter(Boolean).map(p => {
    const i = p.lastIndexOf('=')
    const count = i > 0 ? Number(p.slice(i + 1)) : NaN
    return i > 0 && Number.isFinite(count) ? { note: p.slice(0, i), count } : { note: p, count: 1 }
  })
}

// One line for a sync answer.
export function syncMessage(out) {
  const o = out && out.outcome
  if (o === 'ok') return 'Sync finished: the mirror is up to date'
  if (o === 'stale') return `Sync did not finish${out.error_code ? ` (${out.error_code})` : ''}; the previous mirror stays`
  if (o === 'error') return `Sync failed${out.error_code ? ` (${out.error_code})` : ''}`
  return 'Sync requested'
}

// The explorer's badge text for a node, or '' (the server sends `mirror` only for connector-owned nodes).
export function mirrorText(mirror) {
  if (!mirror || typeof mirror !== 'object') return ''
  const owner = typeof mirror.owner === 'string' && mirror.owner ? ` · owner ${mirror.owner}` : ''
  const t = mirror.mirrored_at ? ` · ${stamp(mirror.mirrored_at)}` : ''
  const stale = mirror.status === 'stale' || mirror.status === 'error' ? ` (${mirror.status})` : ''
  return `mirrored from Databricks${owner}${t}${stale}`
}

// Labels of a mirrored node as an array of strings.
export function mirrorLabels(mirror) {
  return mirror && Array.isArray(mirror.labels) ? mirror.labels.filter(l => typeof l === 'string') : []
}
