// The install-wide detector's anomalies on the Anomalies page: GET /api/anomaly/detections joined with GET /api/incidents.
// The numbers and the grouping are the server's (Rust core); this only joins and words them.
const arr = (x) => (Array.isArray(x) ? x : [])

export const ANOMALY_VIEWS = [
  { id: 'unresolved', label: 'Unresolved' }, { id: 'open', label: 'Open' }, { id: 'acknowledged', label: 'Acknowledged' },
  { id: 'resolved', label: 'Resolved' }, { id: 'suppressed', label: 'Covered by an expectation' }, { id: 'all', label: 'All' },
]
export const ALL_SCOPES = 'all-scopes'
const UNRESOLVED = ['open', 'acknowledged']

/** One row per stored detection: measure, scope, observed vs usual, factor, since, and its incident's status. */
export function anomalyRows(detections, incidents) {
  const byInc = new Map(arr(incidents).map(i => [i.id, i]))
  return arr(detections).filter(Boolean).map(a => {
    const inc = a.incident_id != null ? byInc.get(a.incident_id) : null
    const base = typeof a.baseline === 'number' ? a.baseline : null
    const obs = typeof a.observed === 'number' ? a.observed : null
    return {
      id: a.id, series: a.series, scope: a.scope || 'all', since: a.window_start, observed: obs, baseline: base,
      unit: (inc && inc.summary && inc.summary.unit) || '', factor: base && obs != null && base > 0 ? obs / base : null,
      incidentId: a.incident_id != null ? a.incident_id : null, incident: inc ? inc.number : '',
      runId: a.run_id || (inc && inc.run_id) || null,
      status: a.suppressed_by ? 'suppressed' : inc ? inc.status : 'none', severity: inc ? inc.severity : '',
    }
  })
}

export function filterAnomalies(rows, view, scope) {
  return arr(rows).filter(r => (view === 'all' || (view === 'unresolved' ? UNRESOLVED.includes(r.status) : r.status === view))
    && (!scope || scope === ALL_SCOPES || r.scope === scope))
}
export const viewCounts = (rows) => ANOMALY_VIEWS.map(v => ({ ...v, count: filterAnomalies(rows, v.id, '').length }))
export const scopeOptions = (rows) => [ALL_SCOPES, ...[...new Set(arr(rows).map(r => r.scope))].sort()]

/** "3.4x"; "" when there is no usable baseline. */
export const factorText = (f) => (typeof f === 'number' && isFinite(f) ? `${f >= 10 ? f.toFixed(0) : f.toFixed(1)}x` : '')

/** A scope the detector names "origin/agent" (cost per run) links to that agent's runs; "all" names no one. */
export function scopeAgent(scope) {
  const s = String(scope || '')
  const i = s.indexOf('/')
  if (i < 0 || i === s.length - 1) return null
  return { origin: s.slice(0, i), agent: s.slice(i + 1), to: `/runs?agent=${encodeURIComponent(s.slice(i + 1))}` }
}

/** The page's headline from the detector state and the real counts. */
export function anomalyHeadline(status, rows) {
  if (!status) return 'Loading the detector state'
  if (status.read_error) return 'Could not read the detector state'
  if (!status.on) return 'Detector off: an organisation admin enables it under Admin, Platform settings, Incident detector.'
  if (status.core && status.core !== 'available') return status.why_not_running || 'The detector is not available in this build.'
  if (!status.has_history) return status.why_not_running || 'Detector on, still collecting history.'
  const n = arr(rows).filter(r => UNRESOLVED.includes(r.status)).length
  const w = arr(status.watching).length
  const m = `${w} ${w === 1 ? 'measure' : 'measures'}`
  return n ? `${n} unresolved ${n === 1 ? 'anomaly' : 'anomalies'}; watching ${m}.` : `Detector on, watching ${m}, nothing unusual.`
}
