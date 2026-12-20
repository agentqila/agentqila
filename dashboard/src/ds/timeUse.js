/* Time use (pure, no React): where a run's or a day's wall clock went (model / tools / idle), the idle buckets and the
   estimated re-cache cost of pauses that outlived the prompt cache. Figures are the server's (/api/runs/{id}/time-use,
   /api/time-use/daily, computed in Rust); this file only shapes and words them. The client filter rules are the shared
   ones in clientFilter.js (no second implementation). */

import { clientsToSearch, clientsParam, usageView } from './clientFilter.js'
import { TIMING_COLORS } from '../traceTiming.js'

/** Dataviz reference palette, categorical slots 1-2-3 in order (the request-timing colours cc/wait/stream,
 *  CVD-validated on the app surface): model = slot 1, tools = slot 2, idle = slot 3. Pinned by a test so the meaning of a
 *  colour does not flip between pages. Every segment also carries a text label, so identity is never colour alone. */
export const TIME_COLORS = { model: TIMING_COLORS.cc, tools: TIMING_COLORS.wait, idle: TIMING_COLORS.stream }

export const IDLE_COPY = 'idle / waiting (the proxy cannot tell whether a person or the client was waiting)'
export const UNAVAILABLE_NOTE = 'time-use needs a newer core: the running core cannot compute it yet.'

const arr = x => (Array.isArray(x) ? x : [])
const n0 = v => { const n = Number(v); return Number.isFinite(n) && n > 0 ? n : 0 }
const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`

/** ms -> '850ms' / '1.2s' / '2m 05s' / '1h 02m'. */
export function fmtDur(ms) {
  const n = n0(ms)
  if (n < 1000) return `${Math.round(n)}ms`
  if (n < 60000) return `${(n / 1000).toFixed(1)}s`
  if (n < 3600000) return `${Math.floor(n / 60000)}m ${String(Math.floor((n % 60000) / 1000)).padStart(2, '0')}s`
  return `${Math.floor(n / 3600000)}h ${String(Math.floor((n % 3600000) / 60000)).padStart(2, '0')}m`
}

const usd = v => `$${n0(v).toFixed(2)}`

/** Whole-percent shares of model / tools / idle that sum to exactly 100 (largest remainder); all 0 when nothing. */
export function shares(model, tools, idle) {
  const v = [n0(model), n0(tools), n0(idle)]
  const total = v[0] + v[1] + v[2]
  if (!total) return { model: 0, tools: 0, idle: 0 }
  const raw = v.map(x => (x * 100) / total)
  const out = raw.map(Math.floor)
  let left = 100 - out.reduce((s, x) => s + x, 0)
  const order = raw.map((x, i) => [x - Math.floor(x), i]).sort((a, b) => b[0] - a[0] || a[1] - b[1])
  for (let k = 0; left > 0; k = (k + 1) % 3, left--) out[order[k][1]] += 1
  return { model: out[0], tools: out[1], idle: out[2] }
}

const sharesOf = t => shares(t && t.model_ms, t && t.tool_ms, t && t.idle_ms)

/** One gap's cache wording. recache_usd is a priced counterfactual (an estimate, so labelled). $0 has several causes (no
 *  cache write after the gap, an unpriced model: see unpricedText), so no cause is claimed. */
export function gapText(g) {
  if (!g || !g.cache_expired) return 'cache still warm'
  return n0(g.recache_usd) > 0 ? `cache expired, re-cache ≈ ${usd(g.recache_usd)} estimated` : 'cache expired, re-cache $0'
}

export const statusText = t => (t && t.running ? 'running' : 'finished')
export const untimedText = n => (n0(n) ? `${plural(n0(n), 'call', 'calls')} not timed` : '')

export function truncatedText(d, kind) {
  if (!d || !d.truncated) return ''
  if (kind !== 'daily') return 'showing the first rows only; totals are partial'
  const cap = Number(d.run_cap)  // the backend does not send its cap today; the generic wording is used then
  return Number.isInteger(cap) && cap > 0 ? `showing the first ${cap} runs` : 'showing a partial set of runs'
}

export function unpricedText(d) {
  if (!d || !d.recache_unpriced) return ''
  return `${plural(n0(d.unpriced_calls), 'call', 'calls')} on an unpriced model count as $0 (not priced)`
}

/** The run page's one-line action headline (D38). */
export function headline(t) {
  if (!t || !(n0(t.model_ms) + n0(t.tool_ms) + n0(t.idle_ms))) return 'No timed activity in this run yet'
  const idle = sharesOf(t).idle
  const expired = arr(t.gaps).filter(g => g && g.cache_expired).length
  const head = `${idle}% of this run${t.running ? ' so far' : ''} was idle`
  if (!expired) return `${head}; no pause expired the cache`
  const cost = n0(t.recache_usd) > 0 ? `≈${usd(t.recache_usd)} estimated` : '$0'
  return `${head}; ${plural(expired, 'pause', 'pauses')} expired the cache (${cost})`
}

/** The /cost#time headline over the shown days. */
export function dailyHeadline(days, nDays) {
  const d = arr(days)
  const sum = k => d.reduce((s, x) => s + n0(x && x[k]), 0)
  const t = { model_ms: sum('model_ms'), tool_ms: sum('tool_ms'), idle_ms: sum('idle_ms') }
  if (!(t.model_ms + t.tool_ms + t.idle_ms)) return `No runs with timed activity in the last ${nDays} days`
  const cost = sum('recache_usd')
  const tail = cost > 0 ? `idle pauses cost ≈${usd(cost)} in re-cache (estimated)` : 'no pause needed a priced re-cache'
  return `${sharesOf(t).idle}% of the last ${nDays} days was idle; ${tail}`
}

/** Text alternative of the stacked bar. */
export function shareAlt(t) {
  const s = sharesOf(t)
  return `Model ${s.model}%, tools ${s.tools}%, idle ${s.idle}% of ${fmtDur(t && t.wall_ms)}`
}

export const runTimeUseUrl = id => `/api/runs/${encodeURIComponent(String(id))}/time-use`
export const dailyBase = days => `/api/time-use/daily?days=${Number(days) || 7}`

/** The one request path of the daily section: `list` is the /api/clients rows. clientsQ is '' (no param) for no
 *  selection or one covering every listed client; with the list down the selection is kept. */
export function dailyRequest(days, selected, list) {
  const sel = Array.isArray(selected) ? selected : []
  const all = arr(list).filter(r => r && typeof r.client === 'string').map(r => r.client)
  const filtered = sel.length > 0 && !(all.length > 0 && all.every(c => sel.includes(c)))
  const clientsQ = filtered ? clientsParam(sel) : ''
  const base = dailyBase(days)
  return { base, clientsQ, filtered, url: dailyUrl(days, filtered ? sel : [], all) }
}

/** Refresh the per-run panel while the run is still running; stop once it has finished or failed to load. */
export const shouldPoll = v => !!(v && (v.status === 'running' || (v.kind === 'empty' && v.data && v.data.running)))

/** The daily read's URL: `clients=` only when a subset of the clients is selected (none or all: no param). */
export function dailyUrl(days, selected, all) {
  const q = clientsToSearch('', selected, all)
  return dailyBase(days) + (q ? '&' + q : '')
}

export const topSlowest = (slowest, n = 5) => [...arr(slowest)].filter(s => s && s.label != null).sort((a, b) => n0(b.ms) - n0(a.ms)).slice(0, n)

export const bucketRows = buckets => arr(buckets).map(b => ({ bucket: b.bucket, gaps: n0(b.gaps), time: fmtDur(b.ms) }))

/** Daily rows for the stacked bars, in minutes (one decimal). */
export const dailyRows = days => arr(days).map(d => {
  const m = k => Math.round(n0(d[k]) / 6000) / 10
  return { day: d.day, Model: m('model_ms'), Tools: m('tool_ms'), Idle: m('idle_ms') }
})

/** What to show after a read. A failed FILTERED read clears the figures (usageView); an old core says so instead of an
 *  empty chart; `truncated` and `running` are carried as text. kind: 'error' | 'unavailable' | 'empty' | 'ready'. */
export function viewState({ clientsQ, ok, data, prev }) {
  const v = usageView({ clientsQ, ok, data, prev })
  const d = v.data
  if (d == null) return { kind: 'error', data: null, note: v.note || 'Could not load time use.' }
  if (d.available === false) return { kind: 'unavailable', data: null, note: UNAVAILABLE_NOTE }
  const isDaily = Array.isArray(d.days)
  if (isDaily ? !d.days.length : !(n0(d.wall_ms) || d.running)) return { kind: 'empty', data: d, note: '' }
  return { kind: 'ready', data: d, note: v.note, truncated: truncatedText(d, isDaily ? 'daily' : 'run'), status: isDaily ? '' : statusText(d) }
}
