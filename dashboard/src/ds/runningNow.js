/* Running now (pure, no React): the words for GET /api/runs/running, the runs with a model call or an open span in the last
   2 minutes. The proxy sees requests, not process exits, so "running" is a recent-activity signal and says so. Unknown
   values show as the dash; nothing is invented. */

import { clientLabel } from './clientFilter.js'

export const TITLE = 'Running now'
export const WINDOW_MIN = 2
export const SUBTITLE = `running = activity in the last ${WINDOW_MIN} min; the proxy cannot see a run's true state`
export const EMPTY_TEXT = 'Nothing running'
export const DASH = '—'
export const FOLD_KEY = 'cc.runningNow.open'
export const LIMITED_TEXT = 'Running runs: organization-wide figures need an org-wide read'
export const WAIT_TEXT = 'Checking what is running'

const isNum = v => typeof v === 'number' && Number.isFinite(v)
const arr = x => (Array.isArray(x) ? x : [])

/** The read; `clients` (the Overview's client filter as the ?clients= value, '' = all) narrows it. The window is the server's. */
export const runningUrl = (clients = '') => `/api/runs/running${clients ? `?clients=${encodeURIComponent(clients)}` : ''}`

/** 'a few seconds ago' under 10 s; '42 s ago'; '3 min ago'; '1 h 5 min ago'; unknown or unparseable -> the dash. */
export function agoFrom(iso, nowMs) {
  const t = typeof iso === 'string' ? Date.parse(iso) : NaN
  if (!Number.isFinite(t) || !isNum(nowMs)) return DASH
  const s = Math.max(0, Math.floor((nowMs - t) / 1000))
  if (s < 10) return 'just now'
  if (s < 60) return `${s} s ago`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m} min ago`
  const h = Math.floor(m / 60), r = m % 60
  return r ? `${h} h ${r} min ago` : `${h} h ago`
}

/** '$0.42 est.' for a cost; the dash when not recorded (never $0.00 for a run with no recorded call). */
export function costText(usd) {
  if (!isNum(usd)) return DASH
  return `$${usd.toFixed(usd > 0 && usd < 0.01 ? 4 : 2)} est.`
}

/** '12 calls'; the dash when unknown. */
export function callsText(n) {
  if (!isNum(n)) return DASH
  return `${n.toLocaleString('en-US')} ${n === 1 ? 'call' : 'calls'}`
}

/** One row: the fields as shown (each the dash when unknown), the link and a one-line text for screen readers and tests. */
export function rowModel(r, nowMs, to = p => p) {
  const x = r || {}
  const client = x.client_label || clientLabel(x.client) || DASH
  const model = typeof x.model === 'string' && x.model ? x.model : DASH
  const tool = typeof x.tool_in_flight === 'string' && x.tool_in_flight ? x.tool_in_flight : null
  const m = {
    key: String(x.run_id), run_id: x.run_id, href: to(`/runs/${encodeURIComponent(x.run_id)}`),
    client, model, tool,
    started: agoFrom(x.started_at, nowMs), last: agoFrom(x.last_activity_at, nowMs),
    cost: costText(x.cost_usd), calls: callsText(x.calls),
  }
  m.text = `${client} · ${model} · started ${m.started} · last activity ${m.last} · ${tool ? `${tool} in flight` : 'no tool in flight'} · ${m.calls} · ${m.cost}`
  return m
}

export const rows = (d, nowMs, to) => arr(d && d.runs).map(r => rowModel(r, nowMs, to))

/** The count badge text: the true count ('34' even when 20 are listed); the dash when unknown. */
export function badgeText(d) {
  if (!d || d.available === false || !isNum(d.count)) return DASH
  return String(d.count)
}

/** 'Nothing running' / '3 running' / '34 running, newest 20 shown'; 'not available (reason)' for a read that could not run. */
export function countText(d) {
  if (d && d.available === false) return `not available (${d.reason || 'the read could not run'})`
  if (!d || !isNum(d.count)) return DASH
  if (!d.count) return EMPTY_TEXT
  const shown = arr(d.runs).length
  return d.count > shown ? `${d.count} running, newest ${shown} shown` : `${d.count} running`
}

/** A read that failed (network, 503, 4xx): never silence. */
export const failedText = reason => `not available (${reason || 'the read failed; it will be tried again'})`

/** Remembered fold choice: true / false, or null when none was saved (or storage is unusable). */
export function readFold(storage) {
  try {
    const v = storage && storage.getItem(FOLD_KEY)
    return v === '1' ? true : v === '0' ? false : null
  } catch { return null }
}
export function writeFold(storage, open) {
  try { if (!storage) return false; storage.setItem(FOLD_KEY, open ? '1' : '0'); return true } catch { return false }
}

/** Open or closed: the viewer's saved choice, else open when something is running and closed when nothing is. */
export const resolveOpen = (saved, count) => (typeof saved === 'boolean' ? saved : isNum(count) && count > 0)
