// The "story + action" headline a merged page shows ABOVE its tabs (page-consolidation plan, section 3). Pure: each takes
// what the tab bodies already read and says what is happening in one honest sentence. A headline never replaces content,
// and it never states a figure it does not have: while data is loading or missing it says so.
import { fmtTime } from './format.js'
import { detectorState } from './incidentsBoard.js'
import { setupState } from './debugSetup.js'

/** Marks a status read that failed or was refused (as opposed to an answer that says the detector is off). */
export const REFUSED = 'refused'

const arr = (v) => (Array.isArray(v) ? v : [])

/** Incidents: the detector state (off, warming, watching) with the incident counts when there are any.
 *  `status` is GET /api/anomaly/status (null while loading; undefined/{} treated as the board does), `incidents` the list or null. */
export function incidentsHeadline({ status, incidents, loading = false, excluded = false } = {}) {
  if (loading) return { text: 'Checking the detector and the incident list', tone: 'plain' }
  // Not "the detector is off": that is a claim about the install. Excluded by policy, or a status request that was refused, is not.
  if (excluded) return { text: 'Anomaly detection is excluded by policy: nothing is watched here.', tone: 'plain' }
  if (status === REFUSED) return { text: 'The detector state could not be read (the status request was refused or the feature is excluded), so this page cannot say whether anything is watched.', tone: 'warn' }
  const list = arr(incidents)
  const unresolved = list.filter((r) => r && r.status !== 'resolved').length
  const st = detectorState(status || { core: 'available', on: false, has_history: false }, unresolved)
  const by = (id) => list.filter((r) => r && r.status === id).length
  const counts = list.length ? `; ${by('open')} open, ${by('acknowledged')} acknowledged, ${by('resolved')} resolved` : ''
  const tone = { off: 'warn', unavailable: 'bad', warming: 'info', error: 'bad', watching: unresolved ? 'warn' : 'ok' }[st.kind] || 'plain'
  return { text: `${st.headline}${counts}`, tone }
}

/** Debug: is debug mode on, from GET /api/debug/setup (null while loading). */
export function debugHeadline(resp, loading = false) {
  if (loading && !resp) return { text: 'Checking whether debug mode is on', tone: 'plain', on: false }
  const st = setupState(resp)
  if (st.key === 'on') return { text: 'Debug mode is on: matching live requests are held until a person decides.', tone: 'warn', on: true }
  const text = {
    off: 'Debug mode is off: live requests are not held.',
    no_core: 'Debug mode is not available in this build: live requests are not held.',
    requested_failed: 'Debug mode was asked for but is not running: live requests are not held.',
    unknown: 'Debug mode state is unknown: the proxy did not report it.',
  }[st.key] || 'Debug mode state is unknown.'
  return { text, tone: 'plain', on: false }
}

/** Quality: no figure is claimed here (the score change lives in Results, with its sample size); the headline names the question. */
export const QUALITY_HEADLINE = {
  text: 'Did your last change help? Compare two setups or two runs, then read the score change together with its sample size.',
  tone: 'plain',
}

/** Safety: what Guard did in the last 7 days, from GET /api/rules/analytics?range=7d (the Guard Analytics tab's own read).
 *  d null while loading, REFUSED (or anything unreadable) when the read failed. The text never states a count it did not read. */
export function safetyHeadline(d, loading = false) {
  if (loading && !d) return { text: 'Reading what Guard did this week', tone: 'plain' }
  if (!d || d === REFUSED || typeof d !== 'object' || !d.total) return { text: 'What Guard did this week could not be read, so no count is shown here. The Guard tab has the rules and the firings.', tone: 'warn' }
  const t = d.total
  const n = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : 0)
  const count = n(t.count)
  if (!count) return { text: 'Guard fired no rule in the last 7 days.', tone: 'ok' }
  const top = arr(d.top_rules)[0]
  const topName = top && (top.name || top.rule_id)
  const topText = topName ? ` Rule ${topName} fired most.` : ''
  return { text: `Guard fired ${count} time${count === 1 ? '' : 's'} in the last 7 days (${n(t.previous)} in the 7 days before).${topText}`, tone: count > n(t.previous) ? 'warn' : 'plain' }
}

/** Audit: setting changes in the last 7 days, from GET /api/audit?limit=500 rows (admin only; the same read the Change log makes).
 *  `rows` the array or null; `state`: 'loading' | 'denied' (not an admin) | 'error'. Says "of the last 500 audit rows": it is a window, not a total. */
export function auditHeadline({ rows, state = '', now = Date.now() } = {}, changeRows) {
  if (state === 'loading') return { text: 'Reading the audit log', tone: 'plain' }
  if (state === 'denied') return { text: 'The audit log needs the audit privilege (admin role): ask an admin to open it.', tone: 'plain' }
  if (state === 'error' || !Array.isArray(rows)) return { text: 'The audit log could not be read, so no count is shown here.', tone: 'warn' }
  const week = now - 7 * 86400000
  const recent = changeRows(rows).filter((r) => { const t = Date.parse(r.timestamp); return Number.isFinite(t) && t >= week })
  if (!recent.length) return { text: 'No setting change in the last 7 days (within the last 500 audit rows).', tone: 'ok' }
  const by = new Map()
  for (const r of recent) by.set(r.actor || 'unknown', (by.get(r.actor || 'unknown') || 0) + 1)
  const [who, n] = [...by.entries()].sort((a, b) => b[1] - a[1])[0]
  return { text: `${recent.length} setting change${recent.length === 1 ? '' : 's'} in the last 7 days (within the last 500 audit rows), most by ${who} (${n}).`, tone: 'plain' }
}

/** Cost and savings: what compression took out in the last 30 days, from the Overview `compression` object
 *  (GET /api/overview?since=...). `d` null while loading, REFUSED when unreadable. No "more is possible" figure is claimed here:
 *  that is the Savings tab's "What would save" section, which has its own caveats. */
export function costHeadline(d, loading = false) {
  if (loading && !d) return { text: 'Reading what compression saved', tone: 'plain' }
  const c = d && d !== REFUSED && typeof d === 'object' ? d.compression : null
  const fin = (v) => typeof v === 'number' && Number.isFinite(v)
  if (!c || !fin(c.tokens_saved)) return { text: 'What compression saved could not be read, so no figure is shown here. The Savings tab has the stages.', tone: 'warn' }
  if (!c.tokens_saved) return { text: 'Compression took no tokens out in the last 30 days.', tone: 'plain' }
  const usd = fin(c.usd_saved) ? ', about $' + c.usd_saved.toFixed(2) + ' (estimate)' : ''
  // some requests were measured from older traces: say so, as the Overview and Compression pages do
  const approx = fin(c.approx_requests) && c.approx_requests > 0
  return { text: 'Compression took ' + (approx ? 'about ' : '') + Math.round(c.tokens_saved).toLocaleString('en-US') + ' tokens out in the last 30 days' + usd + '.' + (approx ? ' Some requests are estimated from older traces.' : ''), tone: 'ok' }
}

/** Runs: how many runs of the last 24 hours had a warning or a guard stop, and the one with the most, from GET /api/runs
 *  (`runs[]` with total_warnings, guard_warnings, guard_blocks). d null while loading, REFUSED when unreadable. The window is the
 *  newest 500 runs; the text says so when the answer is full. Returns {text, tone, worst} (worst = run id or ''). */
export function runsHeadline(d, loading = false) {
  if (loading && !d) return { text: 'Reading the last 24 hours of runs', tone: 'plain', worst: '' }
  if (!d || d === REFUSED || typeof d !== 'object' || !Array.isArray(d.runs)) return { text: 'The runs of the last 24 hours could not be read, so no count is shown here.', tone: 'warn', worst: '' }
  const n = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : 0)
  const runs = d.runs.filter((r) => r && r.run_id)
  const score = (r) => n(r.guard_blocks) * 1000 + n(r.guard_warnings) * 10 + n(r.total_warnings)
  const flagged = runs.filter((r) => score(r) > 0)
  const cap = runs.length >= 500 ? ' (the newest 500)' : ''
  if (!runs.length) return { text: 'No run started in the last 24 hours.', tone: 'plain', worst: '' }
  if (!flagged.length) return { text: runs.length + ' run' + (runs.length === 1 ? '' : 's') + ' in the last 24 hours' + cap + ', none with a warning or a guard stop.', tone: 'ok', worst: '' }
  const worst = flagged.slice().sort((a, b) => score(b) - score(a))[0]
  return { text: flagged.length + ' of ' + runs.length + ' runs in the last 24 hours' + cap + ' had a warning or a guard stop.', tone: 'warn', worst: worst.run_id }
}

/** Connect: whether the proxy is reporting and when it last saw a request, from the server's own data-source texts (GET /api/sources
 *  as kept in the store). `sources` null while unread; `error` the last read failure. Nothing is worked out here: the sentence is
 *  the proxy source's state and text, plus its "Last request ..." line when the server sent one. */
export function connectHeadline(sources, error = '', { excluded = false } = {}) {
  if (excluded) return { text: 'The data sources are excluded by policy, so this page cannot say whether the proxy is reporting.', tone: 'plain' }
  const rows = sources && Array.isArray(sources.sources) ? sources.sources : []
  const proxy = rows.find((r) => r && r.id === 'proxy')
  if (!proxy) {
    return error
      ? { text: 'The data sources could not be read (' + error + '), so whether your agent reaches the proxy is not known here.', tone: 'warn' }
      : { text: 'Reading whether your agent reaches the proxy', tone: 'plain' }
  }
  const d = proxy.detail || {}
  const last = typeof d.last_request_at === 'number' ? ' Last request ' + fmtTime(d.last_request_at, { year: true }) + '.' : ''
  const bad = proxy.state === 'down' || proxy.state === 'silent'
  return { text: 'Proxy: ' + String(proxy.state || 'unknown') + '. ' + String(proxy.text || '') + last, tone: bad ? 'warn' : proxy.state === 'reporting' ? 'ok' : 'plain' }
}

/** For a shared-mode principal without an org-level read: the headline says why it shows no figure instead of fetching org-wide data. */
export const LIMITED_HEADLINE = { text: 'Organization-wide figures need an org-wide read: ask an admin.', tone: 'plain' }
