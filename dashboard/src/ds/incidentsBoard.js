// View logic of the Incidents board (detector incidents, slice I-5): plain definitions, status and severity words, the
// detector state line, the sidebar badge decision, the explain panel model. Pure functions; the page only renders them.
// What the numbers mean is decided by the server (Rust core); nothing here detects or scores anything.

export const DEFINITIONS = {
  anomaly: {
    term: 'Anomaly',
    plain: 'One measure that is far from its own history. It says something changed, not that something is wrong.',
    example: 'Cache miss rate was 38% in the last hour; over the last 14 days it ranged from 2% to 6%.',
  },
  incident: {
    term: 'Incident',
    plain: 'A grouped, actionable event that needs a person. Anomalies of the same measure within 6 hours are joined into one incident, so one problem is one line.',
    example: 'Three hours of high cache misses become one incident, "Cache-miss rate far above its usual level".',
  },
}

export const STATUS = [
  { id: 'open', label: 'Open', tone: 'bad', help: 'Nobody has looked yet.' },
  { id: 'acknowledged', label: 'Acknowledged', tone: 'warn', help: 'A person has seen it and owns it.' },
  { id: 'resolved', label: 'Resolved', tone: 'ok', help: 'Closed by a person, or by itself after the measure stayed normal for 6 buckets in a row.' },
]
export const SEVERITY = [
  { id: 'suspected', label: 'Suspected', tone: 'info', help: 'One anomaly so far.' },
  { id: 'confirmed', label: 'Confirmed', tone: 'warn', help: 'A guard stop or quality trip is linked, or 3 or more anomalies.' },
  { id: 'critical', label: 'Critical', tone: 'bad', help: 'A security-class event, such as a burst of denied tools.' },
]
export const statusInfo = (id) => STATUS.find(s => s.id === id) || { id, label: String(id || ''), tone: 'plain', help: '' }
export const severityInfo = (id) => SEVERITY.find(s => s.id === id) || { id, label: String(id || ''), tone: 'plain', help: '' }

/** Chip counts for the status filter: All first, then each status; unresolved first sorting is the server's. */
export function chipCounts(rows) {
  const list = Array.isArray(rows) ? rows : []
  return [{ id: 'all', label: 'All', count: list.length }, ...STATUS.map(s => ({ id: s.id, label: s.label, count: list.filter(r => r.status === s.id).length }))]
}
export const byChip = (rows, chip) => (Array.isArray(rows) ? rows : []).filter(r => !chip || chip === 'all' || r.status === chip)

const pad = (n) => String(n).padStart(2, '0')
/** "2026-11-05 14:30 UTC" from epoch seconds; "" for anything else. */
export function fmtTime(sec) {
  if (typeof sec !== 'number' || !isFinite(sec)) return ''
  const d = new Date(sec * 1000)
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} UTC`
}

/** A number in the series' unit (the server sends the unit with the summary). */
export function fmtUnit(unit, x) {
  if (typeof x !== 'number' || !isFinite(x)) return ''
  if (unit === 'usd') return Math.abs(x) >= 100 ? `$${x.toFixed(0)}` : `$${x.toFixed(2)}`
  if (unit === 'fraction') return `${(x * 100).toFixed(1)}%`
  if (unit === 'ms') return `${x.toFixed(0)} ms`
  if (unit === 'tokens') return `${x.toFixed(0)} tokens`
  if (unit === 'count') return x.toFixed(0)
  return x.toFixed(2)
}

const maxHistory = (status) => Math.max(0, ...Object.values((status && status.history) || {}).map(h => Number(h && h.history_days) || 0))

/**
 * The detector's state from GET /api/anomaly/status: {kind, headline, detail}. kind is one of unavailable, loading, off,
 * warming, error, watching. Never a bare "No data".
 */
/** The Incidents page (Open tab) holds the detector settings. */
export const DETECTOR_SETTINGS_PATH = '/incidents'
export const DETECTOR_UNREADABLE = 'Could not read the detector state'
/** GET /api/anomaly/status that never hides a failure: the body, or `{read_error}`. A failed read is not "the detector is off". */
export const readDetectorStatus = (fetchJson) => fetchJson('/api/anomaly/status').catch((e) => ({ read_error: (e && e.message) || 'the request failed' }))
export const detectorUnreadable = (status) => !!(status && status.read_error)

export function detectorState(status, openCount = 0) {
  if (!status) return { kind: 'loading', headline: 'Loading the detector state', detail: '' }
  if (detectorUnreadable(status)) return { kind: 'unreadable', headline: DETECTOR_UNREADABLE, detail: `The status read failed: ${status.read_error}. The detector may be on or off; this page cannot tell.` }
  if (status.core === 'unavailable') {
    return { kind: 'unavailable', headline: 'The detector is not available', detail: 'This install runs a native core that is older than the dashboard, so the detector cannot run. Update the install so the dashboard and the core are one version.' }
  }
  if (!status.on) {
    return { kind: 'off', headline: 'The detector is off', detail: 'Nothing is being watched, so this list is empty by design, not because everything is fine. It is off by default.' }
  }
  const have = maxHistory(status)
  if (!status.has_history) {
    return { kind: 'warming', headline: `Warming up: it needs ${status.needs || '7 days of history'}; the longest series has ${have.toFixed(1)} days`, detail: 'It is switched on and checks every few minutes, but no series has enough history to tell normal from unusual yet.' }
  }
  const tick = status.tick || {}
  if (tick.last_error) {
    return { kind: 'error', headline: 'On, but the last check failed', detail: `The last check ended with ${tick.last_error}. The detector does nothing until it recovers; the server log has the details.` }
  }
  const n = (status.watching || []).length
  return { kind: 'watching', headline: openCount ? `On, watching ${n} series, ${openCount} open` : `On, watching ${n} series, nothing unusual`, detail: n < 7 ? `${7 - n} series have too little history and are not watched yet.` : '' }
}

/** What the empty list says, by detector state; null when there is nothing to explain. */
export function emptyText(state, filtered) {
  if (filtered) return 'No incident matches this filter.'
  if (state.kind === 'off') return 'No incidents because the detector is off.'
  if (state.kind === 'warming') return 'No incidents yet: the detector is still collecting history.'
  if (state.kind === 'unavailable') return 'No incidents because the detector cannot run.'
  if (state.kind === 'watching') return 'No incidents. Everything it watches is inside its usual range.'
  return ''
}

/** Sidebar badge text, or null. Only when the server says the detector is on and has history, and something is unresolved. */
export function badgeText(summary) {
  if (!summary || summary.show_badge !== true) return null
  const n = Number(summary.unresolved) || 0
  return n > 0 ? (n > 99 ? '99+' : String(n)) : null
}

/** May this person acknowledge or resolve? The core's permission list when loaded; the role otherwise. */
export function canChange(role, permissions) {
  if (Array.isArray(permissions)) return permissions.includes('write')
  return role === 'admin' || role === 'operator'
}
export const CHANGE_REASON = 'Needs the write privilege (operator or admin role)'

/** Which buttons an incident offers. */
export function actionsFor(incident) {
  const s = incident && incident.status
  return { acknowledge: s === 'open', resolve: s === 'open' || s === 'acknowledged', assign: s === 'open' || s === 'acknowledged' }
}

/** The Explain panel: sentences from the server (Rust), the numbers, the window and the linked runs. */
export function explainModel(inc) {
  if (!inc) return null
  const s = inc.summary || {}
  const w = inc.what_changed || {}
  const unit = s.unit || w.unit || ''
  const rows = []
  if (typeof w.observed === 'number') rows.push(['Observed', fmtUnit(unit, w.observed)])
  if (typeof w.baseline_median === 'number') rows.push(['Usual level (median of its own history)', fmtUnit(unit, w.baseline_median)])
  if (typeof w.mad === 'number' && w.mad > 0) rows.push(['Usual spread (MAD)', fmtUnit(unit, w.mad)])
  if (typeof w.robust_z === 'number') rows.push(['Distance in robust deviations', Math.abs(w.robust_z).toFixed(1)])
  if (w.window_start) rows.push(['Window', `${fmtTime(w.window_start)} to ${fmtTime(w.window_end)}`])
  return {
    what: s.what || inc.title || '',
    versus: s.versus || '',
    why: s.why || '',
    todo: Array.isArray(s.todo) ? s.todo : [],
    rows,
    runs: (inc.runs || []).map(r => ({ id: r.run_id, to: `/runs/${r.run_id}` })),
    events: (inc.events || []).map(e => ({ id: e.id, when: fmtTime(e.at), kind: e.kind, actor: e.actor })),
  }
}

export const EVENT_WORDS = {
  opened: 'Opened', anomaly_added: 'Another anomaly joined', severity_changed: 'Severity rose', acknowledged: 'Acknowledged',
  resolved: 'Resolved by a person', auto_resolved: 'Resolved itself (back inside its usual range)', reopened: 'Reopened',
  assigned: 'Owner changed', marked_expected: 'Marked as expected', exceeds_expectation: 'Went beyond what was expected',
  escalation: 'Escalated: still open and unacknowledged',
}
export const eventWord = (k) => EVENT_WORDS[k] || String(k || '')

// ---- owners ---------------------------------------------------------------------------------------------------------

/** What the Owner column and the Explain panel show: the person or group, "unassigned", or the name left by an acknowledge. */
export function ownerLabel(inc) {
  if (!inc) return 'unassigned'
  if ((inc.owner_type === 'user' || inc.owner_type === 'group') && inc.owner_id) {
    if (inc.owner_valid === false) return 'unassigned'
    return (inc.owner_name || inc.owner_id) + (inc.owner_type === 'group' ? ' (group)' : '')
  }
  return inc.owner || 'unassigned'
}
export const OWNER_FILTERS = [{ id: '', label: 'All' }, { id: 'me', label: 'Assigned to me' }, { id: 'unassigned', label: 'Unassigned' }]
/** The list URL for an owner filter ('', 'me', 'unassigned'). */
export const listUrl = (owner) => (owner === 'me' || owner === 'unassigned' ? `/api/incidents?owner=${owner}` : '/api/incidents')
/** The picker's options: users, then groups; ids and names only. */
export function ownerOptions(owners) {
  const list = Array.isArray(owners) ? owners : []
  const by = (k) => list.filter(o => o.kind === k).map(o => ({ value: o.id, label: o.name || o.id, kind: k }))
  return { users: by('user'), groups: by('group') }
}
/** May this person assign (the write privilege, like acknowledge)? */
export const canAssign = canChange
export const ASSIGN_REASON = CHANGE_REASON

// ---- expectations ---------------------------------------------------------------------------------------------------

export const EXPECT_DEFAULT_DAYS = 30
export const EXPECT_MAX_DAYS = 180
export const EXPECT_DEFAULT_CAP = 1.5
export const EXPECT_DAY_CHOICES = [7, 14, 30, 60, 90, 180]
export const EXPECT_CAP_CHOICES = [1.25, 1.5, 2, 3]
export const EXPECT_CONFIRM_TEXT = 'EXPECTED'
export const WEEKDAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
export const EXPECT_REASON = 'Needs the configuration privilege (admin role): an expectation keeps a measure out of the incident list'
/** Create, renew and revoke need the configuration privilege. */
export function canExpect(role, permissions) {
  if (Array.isArray(permissions)) return permissions.includes('config')
  return role === 'admin'
}

const hh = (h) => `${pad(h)}:00`
/** "Monday and Wednesday, 09:00 to 17:00 UTC" or "any time"; a range that wraps midnight says so. */
export function windowText(w) {
  if (!w) return 'any time'
  const days = Array.isArray(w.days) ? [...new Set(w.days)].filter(d => d >= 0 && d <= 6).sort((a, b) => a - b) : []
  const names = days.length === 0 || days.length === 7 ? 'every day' : days.length === 1 ? WEEKDAYS[days[0]] : days.slice(0, -1).map(d => WEEKDAYS[d]).join(', ') + ' and ' + WEEKDAYS[days[days.length - 1]]
  const s = Number(w.start_hour), e = Number(w.end_hour)
  const range = s === 0 && e === 24 ? 'all day' : `${hh(s)} to ${hh(e)} UTC${s > e ? ' (past midnight)' : ''}`
  return `${names}, ${range}`
}

/** The recurrence the form holds -> the object the API takes (null = any time). */
export function windowOf(form) {
  if (!form || form.recurring !== true) return null
  return { days: [...(form.weekdays || [])].sort((a, b) => a - b), start_hour: Number(form.start_hour), end_hour: Number(form.end_hour) }
}
/** Problems in the form (empty = ok): the reason is required, the expiry is 1 to 180 days, the hours differ. */
export function expectProblems(form) {
  const out = []
  if (!String(form.reason || '').trim()) out.push('Say why this is expected.')
  const d = Number(form.days)
  if (!Number.isInteger(d) || d < 1 || d > EXPECT_MAX_DAYS) out.push(`Choose 1 to ${EXPECT_MAX_DAYS} days.`)
  if (form.recurring && Number(form.start_hour) === Number(form.end_hour)) out.push('The start and end hour must differ.')
  return out
}
/** Query string of the preview endpoint. */
export function previewQuery(form) {
  const q = new URLSearchParams()
  q.set('days', String(Number(form.days) || EXPECT_DEFAULT_DAYS))
  q.set('cap_factor', String(Number(form.cap_factor) || EXPECT_DEFAULT_CAP))
  const w = windowOf(form)
  if (w) { q.set('window_days', w.days.join(',')); q.set('start_hour', String(w.start_hour)); q.set('end_hour', String(w.end_hour)) }
  return q.toString()
}
/** Body of POST /api/incidents/{id}/expect. */
export function expectBody(form, confirmed = false) {
  const b = { reason: String(form.reason || '').trim(), days: Number(form.days), cap_factor: Number(form.cap_factor), window: windowOf(form) }
  if (confirmed) b.confirm_text = EXPECT_CONFIRM_TEXT
  return b
}
/** The plain sentence for the preview: what it would have done over the last 30 days. `needsConfirm` when it cannot be computed. */
export function previewModel(p) {
  if (!p) return { kind: 'loading', text: 'Working out what this would have hidden over the last 30 days…', needsConfirm: false }
  if (p.error) return { kind: 'error', text: 'The preview could not be worked out.', needsConfirm: true }
  if (p.computable !== true) return { kind: 'unavailable', text: p.why || 'It could not be worked out from the stored history.', needsConfirm: true }
  const days = p.days || 30
  const inc = `Would have suppressed ${p.incidents_suppressed} of the last ${days} days' ${p.incidents} incident${p.incidents === 1 ? '' : 's'}`
  const det = ` (${p.detections_suppressed} of ${p.detections} detection${p.detections === 1 ? '' : 's'}).`
  const ex = p.detections_exceeding ? ` ${p.detections_exceeding} would still have opened an incident because they went beyond the band.` : ''
  return { kind: 'ok', text: inc + det + ex, needsConfirm: false }
}
/** The band in words: "up to 60.0%" (above) or "down to ..." (below). */
export function bandText(band, unit) {
  if (!band || typeof band.limit !== 'number') return ''
  return `${band.side === 'below' ? 'down to' : 'up to'} ${fmtUnit(unit, band.limit)}`
}
/** How an expectation's expiry reads, and whether to warn: lapsed, within the review window, or fine. */
export function expiryInfo(e) {
  if (!e) return { text: '', tone: 'plain' }
  if (e.status === 'revoked') return { text: 'revoked', tone: 'plain' }
  if (e.status === 'lapsed' || e.lapsed) return { text: 'lapsed', tone: 'bad' }
  const n = typeof e.days_left === 'number' ? e.days_left : null
  if (n === null) return { text: fmtTime(e.expires_at), tone: 'plain' }
  const text = n <= 1 ? 'expires within a day' : `expires in ${n} days`
  return { text, tone: e.needs_review ? 'warn' : 'ok' }
}
/** "12 detections in 3 incidents; last matched ..." or "has not matched anything yet". */
export function suppressedText(e) {
  if (!e || !e.matched) return 'has not matched anything yet'
  const inc = e.suppressed_incidents || 0
  return `${e.matched} detection${e.matched === 1 ? '' : 's'} in ${inc} incident${inc === 1 ? '' : 's'}; last matched ${fmtTime(e.last_matched_at)}`
}
/** Expectations that need a look (they lapse within a week, or already have): for the warning line. */
export const reviewCount = (rows) => (Array.isArray(rows) ? rows : []).filter(e => e.needs_review).length
/** The Detections tab state cell. */
export function detectionState(a) {
  if (a && a.suppressed_by) return { text: `Suppressed by expectation #${a.suppressed_by}`, tone: 'info' }
  if (a && a.exceeds_by) return { text: `Exceeds expectation #${a.exceeds_by}`, tone: 'warn' }
  return { text: a && a.incident_id ? 'In an incident' : '', tone: 'plain' }
}
