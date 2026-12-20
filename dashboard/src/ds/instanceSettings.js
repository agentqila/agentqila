// Pure helpers for the editable instance settings (GET/PUT/DELETE /api/settings/instance). The server (Rust registry) is the
// authority on validity; draftProblem only keeps Save from sending an obviously out-of-range value.
import { forbiddenWords } from './errorWords.js'

/** Why the draft cannot be saved ('' when it can). draft: a string (flag, int) or an array of origins. */
export function draftProblem(item, draft) {
  if (item.kind === 'flag' || item.kind === 'choice') return (item.options || []).includes(draft) ? '' : 'Pick one of the listed values'
  if (item.kind === 'text') {
    const t = String(draft ?? '').trim()
    return t && (item.max == null || t.length <= item.max) ? '' : `Enter 1 to ${item.max ?? 200} characters`
  }
  if (item.kind === 'int') {
    const t = String(draft ?? '').trim()
    if (!/^-?\d+$/.test(t)) return 'Enter a whole number'
    const n = Number(t)
    if (item.min != null && n < item.min) return `At least ${item.min}`
    if (item.max != null && n > item.max) return `At most ${item.max}`
    return ''
  }
  if (item.kind === 'secret_url') {
    const t = String(draft ?? '').trim()
    if (!t) return 'Enter the https URL (use Remove to clear it)'
    if (!/^https:\/\/[^\s/?#@]+/.test(t)) return 'Starts with https:// and has a host'
    return item.max != null && t.length > item.max ? `At most ${item.max} characters` : ''
  }
  if (item.kind === 'origins') {
    const list = Array.isArray(draft) ? draft : []
    if (item.max != null && list.length > item.max) return `At most ${item.max} origins`
    return list.every(o => /^https?:\/\/\S+$/.test(o)) ? '' : 'Each origin starts with http:// or https://'
  }
  return ''
}

/** The wire string for a draft. */
export function draftValue(item, draft) {
  return item.kind === 'origins' ? (Array.isArray(draft) ? draft.join(',') : '') : String(draft ?? '').trim()
}

async function call(fetchFn, path, opts, onSaved) {
  try {
    const r = await fetchFn(path, { keepSession: true, ...opts })
    const j = await r.json().catch(() => ({}))
    if (!r.ok) return { error: forbiddenWords(j.error, j.reason || j.error || `Refused (HTTP ${r.status})`) }
    if (onSaved) onSaved(j)
    return { error: '', body: j }
  } catch (_) { return { error: 'Could not reach the server.' } }
}

const url = name => `/api/settings/instance/${encodeURIComponent(name)}`

export const saveInstanceSetting = (fetchFn, name, value, onSaved) =>
  call(fetchFn, url(name), { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ value }) }, onSaved)

export const clearInstanceSetting = (fetchFn, name, onSaved) => call(fetchFn, url(name), { method: 'DELETE' }, onSaved)

/** {name: item} of the editable entries of a GET /api/settings/instance body. */
export function mergeInstance(body) {
  const out = {}
  for (const i of (body && Array.isArray(body.items) ? body.items : [])) if (i && i.editable) out[i.name] = i
  return out
}
