/* Quiet open runs (pure, no React): the words for GET /api/runs/stale. A run is "quiet" when it still has an open span but
   its family has shown no usage and no span activity for N minutes. A proxy sees requests, not process exits, so it cannot
   tell a finished run from one that stopped: the wording is "no activity for N min", never a verdict about the process. */

import { clientLabel } from './clientFilter.js'

/** Offered thresholds; 25 is the longest because the dashboard's reaper closes a span idle for 30 minutes. */
export const MINUTES = [5, 10, 15, 25]
export const DEFAULT_MINUTES = 5
export const NOT_A_VERDICT = 'The proxy sees requests, not process exits, so it cannot tell a finished run from one that stopped.'
export const READ_FAILED = '— (the quiet-run read failed; it will be tried again)'

const isNum = v => typeof v === 'number' && Number.isFinite(v)
const arr = x => (Array.isArray(x) ? x : [])

/** A usable minutes value (one of MINUTES), else the default. */
export function cleanMinutes(v) {
  const n = Number(v)
  return MINUTES.includes(n) ? n : DEFAULT_MINUTES
}

/** The read; `client` (the Runs page's client filter, '' = all) narrows it with ?clients=. */
export const staleUrl = (minutes, client = '') => `/api/runs/stale?minutes=${cleanMinutes(minutes)}${client ? `&clients=${encodeURIComponent(client)}` : ''}`

/** 420 -> '7 min ago'; 3900 -> '1 h 5 min ago'; under a minute -> 'under a minute ago'; unknown -> '—'. */
export function agoText(seconds) {
  if (!isNum(seconds) || seconds < 0) return '—'
  const m = Math.floor(seconds / 60)
  if (m < 1) return 'under a minute ago'
  if (m < 60) return `${m} min ago`
  const h = Math.floor(m / 60), r = m % 60
  return r ? `${h} h ${r} min ago` : `${h} h ago`
}

/** The one Quiet runs wording (this strip and the Overview's, ds/runActivity.js): about activity, never a verdict.
 *  `open` keeps this page's wording ("open run"); `more` marks a truncated count. */
export function quietText(n, minutes = DEFAULT_MINUTES, { open = false, more = false } = {}) {
  const run = open ? 'open run' : 'run'
  if (!n) return `No ${run} is quiet (no activity for ${minutes}+ min)`
  return `${n}${more ? '+' : ''} ${run}${n === 1 ? '' : 's'} with no activity for ${minutes}+ min`
}

/** '2 open runs with no activity for 5+ min' / 'No open run is quiet (no activity for 5+ min)'. */
export function summaryText(d) {
  if (d && d.available === false) return `Quiet runs: not available (${d.reason || 'the read could not run'})`
  const n = d && isNum(d.count) ? d.count : 0
  const m = d && isNum(d.minutes) ? d.minutes : DEFAULT_MINUTES
  return quietText(n, m, { open: true, more: !!(d && d.truncated) })
}

/** One row: 'Claude Code · last activity 7 min ago · Bash in flight'. */
export function rowText(r) {
  const x = r || {}
  const who = x.client_label || clientLabel(x.client)
  const tool = x.tool_in_flight ? ` · ${x.tool_in_flight} in flight` : ''
  return `${who} · last activity ${agoText(x.idle_s)}${tool}`
}

export const rows = d => arr(d && d.runs).map(r => ({ key: r.run_id, href: `/runs/${encodeURIComponent(r.run_id)}`, text: rowText(r), run_id: r.run_id }))

/** The note under the list: the server's, else the fixed one. */
export const noteText = d => (d && d.note) || NOT_A_VERDICT
