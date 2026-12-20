// Data sources model: pure functions over the GET /api/sources answer. Every state, warning and the chip colour is the
// server's (Rust, cc-scale sources); this file only turns them into words, tones and sentences for the screen.

import { fmtTime } from './format.js'

export const STATE_LABEL = {
  ok: 'Reporting', idle: 'Idle', silent: 'Silent', down: 'Down', off: 'Off', excluded: 'Excluded by policy', not_configured: 'Not set up or never seen',
}

const STATE_TONE = {
  ok: 'text-emerald-300', idle: 'text-gray-300', silent: 'text-amber-300', down: 'text-red-300', off: 'text-gray-500', excluded: 'text-gray-500',
  not_configured: 'text-gray-500',
}
export const stateTone = (s) => STATE_TONE[s] || 'text-gray-400'

const CHIP_CLASS = {
  green: 'bg-emerald-500/10 text-emerald-300 border-emerald-500/30',
  amber: 'bg-amber-500/10 text-amber-300 border-amber-500/30',
  red: 'bg-red-500/10 text-red-300 border-red-500/30',
  grey: 'bg-white/5 text-gray-400 border-white/10',
}
const DOT_CLASS = { green: 'bg-emerald-400', amber: 'bg-amber-400', red: 'bg-red-400', grey: 'bg-gray-500' }

/** "3 min ago", "2 h ago", "4 d ago"; '' without a time. */
export function ago(t, now) {
  if (typeof t !== 'number' || !Number.isFinite(t)) return ''
  const s = Math.max(0, (now - t))
  if (s < 90) return 'just now'
  if (s < 5400) return `${Math.round(s / 60)} min ago`
  if (s < 129600) return `${Math.round(s / 3600)} h ago`
  return `${Math.round(s / 86400)} d ago`
}

/** The chip: {colour, label, cls, dot, tip}. The tip says why and since when; a missing answer reads as grey. */
export function chipView(payload, now = Date.now() / 1000) {
  const c = payload && payload.chip
  if (!c) return { colour: 'grey', label: 'Sources', cls: CHIP_CLASS.grey, dot: DOT_CLASS.grey, tip: 'The data sources have not been read yet.' }
  const since = typeof c.since === 'number' ? ` Since ${fmtTime(c.since, { year: true })} (${ago(c.since, now)}).` : ''
  return { colour: c.colour, label: c.label, cls: CHIP_CLASS[c.colour] || CHIP_CLASS.grey, dot: DOT_CLASS[c.colour] || DOT_CLASS.grey,
    tip: `${c.text}${since}` }
}

/** One line for an empty page when a source is down or silent ('' when none is): why "No data available" may be so. */
export function sourceNote(payload, now = Date.now() / 1000) {
  const bad = ((payload && payload.sources) || []).filter((s) => s.state === 'down' || s.state === 'silent')
  if (!bad.length) return ''
  const s = bad[0]
  const since = typeof s.since === 'number' ? ` (since ${ago(s.since, now)})` : ''
  return `A data source may be the cause: ${s.text}${since}`
}

/** The panel's rows: label, state, tone, sentence and the detail lines to show under it. */
export function sourceRows(payload, now = Date.now() / 1000) {
  return ((payload && payload.sources) || []).map((s) => ({
    id: s.id, label: s.label, state: s.state, stateLabel: STATE_LABEL[s.state] || s.state, tone: stateTone(s.state), text: s.text,
    since: typeof s.since === 'number' ? ago(s.since, now) : '', lines: detailLines(s, now),
  }))
}

const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`

/** Facts under a source's sentence (counts, versions, times); only what the server sent. */
export function detailLines(s, now) {
  const d = (s && s.detail) || {}
  const out = []
  if (s.id === 'proxy') {
    if (d.version) out.push(`Version ${d.version}${d.core_match === false ? ' (running an older version than the install)' : d.core_match === true ? ', up to date' : ''}`)
    if (d.loader_failures) out.push(`Settings loader failures: ${d.loader_failures}`)
    if (typeof d.last_request_at === 'number') out.push(`Last request ${ago(d.last_request_at, now)}`)
    if (typeof d.requests_per_min === 'number') out.push(`${d.requests_per_min} requests per minute (last 5 min)`)
    if (d.replicas) out.push(`${d.replicas.ready} of ${plural(d.replicas.live, 'live replica')} ready`)
    for (const u of d.upstreams || []) {  // one health line per routed upstream (CC_UPSTREAMS_FILE)
      const health = u.refusal ? `refused (${u.refusal})` : u.circuit === 'open' ? 'unavailable (circuit open)'
        : u.circuit === 'half_open' ? 'recovering (testing one request)' : 'healthy'
      out.push(`Upstream ${u.id} (${u.host}, ${u.family}): ${health}${u.last_error_class ? `, last error ${u.last_error_class}` : ''}`)
    }
  } else if (s.id === 'embedded') {
    if (d.placement) out.push(`Placement: ${d.placement === 'proxy_only' ? 'proxy only' : 'proxy or embedded'}`)
    if (d.hosts_ever) out.push(`${plural(d.hosts_24h || 0, 'host')} in the last 24 hours (${d.hosts_ever} ever)`)
    if (d.languages && d.languages.length) out.push(`Languages: ${d.languages.join(', ')}`)
    if (d.sdk_versions && d.sdk_versions.length) out.push(`SDK versions: ${d.sdk_versions.join(', ')}`)
    if (typeof d.last_upload_at === 'number') out.push(`Last upload ${ago(d.last_upload_at, now)}`)
    if (d.calls_24h) out.push(`${plural(d.calls_24h, 'embedded call')} in the last 24 hours`)
  } else if (s.id === 'mcp' || s.id === 'a2a') {
    if (typeof d.calls_24h === 'number') out.push(`${plural(d.calls_24h, 'call')} in the last 24 hours`)
  }
  return out
}

/** "Last seen via proxy, 3 min ago" for the Connect page; '' before any path has been seen. */
export function viaLine(payload, now = Date.now() / 1000) {
  const v = payload && payload.last_seen_via
  if (!v) return ''
  return `Last seen via ${PATH_LABEL[v.path] || v.path}, ${ago(v.at, now)}`
}

// ---- the path label ----------------------------------------------------------------------------------------------
export const PATH_LABEL = { proxy: 'proxy', embedded: 'embedded SDK', gateway: 'gateway', hybrid: 'hybrid' }
export const PATH_HELP = {
  proxy: 'Every request of this run went through the proxy.',
  embedded: 'Every call of this run was made by an embedded SDK host and uploaded.',
  gateway: 'This run came in through an MCP or A2A gateway call.',
  hybrid: 'This run has both proxy and embedded (or gateway) calls.',
}
/** Filter choices for the Runs list: the server's RUN_PATHS. */
export const PATHS = [
  { id: 'proxy', label: 'Proxy' }, { id: 'embedded', label: 'Embedded SDK' }, { id: 'gateway', label: 'Gateway' },
  { id: 'hybrid', label: 'Hybrid' }, { id: 'unrecorded', label: 'Not recorded' },
]
/** Badge of a run: {id, label, title, muted}. A run written before the label existed reads 'not recorded' (never guessed). */
export function pathBadge(r) {
  const p = r && r.path
  if (p && PATH_LABEL[p]) return { id: p, label: PATH_LABEL[p], title: PATH_HELP[p], muted: false }
  return { id: 'unrecorded', label: 'not recorded', title: 'This run was written before the path was recorded, so how it came in is not known.', muted: true }
}

/** The Overview split rows with their shares of requests, cost and savings (0 when the total is 0). */
export function splitRows(split) {
  const rows = (split && Array.isArray(split.paths)) ? split.paths : []
  const t = (split && split.totals) || {}
  const share = (v, tot) => (tot > 0 ? Math.round((v / tot) * 1000) / 10 : 0)
  return rows.map((r) => ({
    ...r, label: r.path === 'unrecorded' ? 'Not recorded' : (PATH_LABEL[r.path] || r.path),
    requestShare: share(r.requests, t.requests), costShare: share(r.cost_usd, t.cost_usd), savingsShare: share(r.savings_usd, t.savings_usd),
  }))
}

// ---- classification coverage (origin) ----------------------------------------------------------------------------
export const REASON_LABEL = {
  continued: 'a resumed session', hook: 'a hook prompt', notification: 'a notification', nudge: 'an automated nudge',
  no_prompt: 'no prompt seen', not_recorded: 'reason not recorded (older run)',
}
export const LEGACY_LABEL = 'recorded before classification'

/** The coverage figure: {value, sub, tone, reasons}. Coverage = the share of classifiable runs whose origin could be decided
    (100% minus the unknown rate); runs recorded before classification existed are left out of it and named in the sub line.
    A zero unknown rate reads '100% decided' (never missing data); no classifiable run at all reads 'n/a' with the reason. */
export function coverageFigure(cov) {
  if (!cov || typeof cov !== 'object') return null
  const n = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : 0)
  const judged = n(cov.judged), unknown = n(cov.unknown), legacy = n(cov.legacy)
  const rate = typeof cov.unknown_rate === 'number' ? cov.unknown_rate : (judged > 0 ? unknown / judged : null)
  const reasons = Object.entries(cov.unknown_reasons || {}).sort((a, b) => b[1] - a[1]).map(([k, c]) => `${c} ${REASON_LABEL[k] || k}`)
  const left = legacy ? ` · ${legacy} ${LEGACY_LABEL}, left out` : ''
  return {
    value: rate === null ? 'n/a' : `${Math.round((1 - rate) * 1000) / 10}% decided`,
    sub: rate === null ? `no classifiable run in this window${left}` : `${unknown} of ${judged} classifiable runs unknown${left}`,
    tone: rate !== null && rate > 0.1 ? 'text-amber-300' : 'text-white',
    reasons,
  }
}
