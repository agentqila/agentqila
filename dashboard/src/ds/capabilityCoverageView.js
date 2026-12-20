// Capability coverage matrix: GET /api/w/{ws}/governance/capability-coverage ->
// {days, generated_at, filters, subjects: [{kind, id, application_id, application_name, mode, department, environment,
//  cells: {angle: {state, reason}}}], totals: {angle: {covered, gap, not_supported, not_applicable, pct, status}},
//  trend: [{day, angle, covered, gap, not_supported, pct}]}. The server's key names are mapped in matrixRows only.

import { OBSERVE_ONLY_REASON } from './observedOnly.js'

export const ANGLE_LABEL = [
  ['observability', 'Observability'], ['data_guard', 'Data guard'], ['tool_governance', 'Tool governance'],
  ['compression', 'Compression'], ['evaluation', 'Evaluation'], ['finops', 'FinOps'], ['audit', 'Audit and compliance'],
  ['identity', 'Identity and access'], ['reliability', 'Reliability and incidents'],
]
export const STATE_LABEL = { covered: 'Covered', gap: 'Gap', not_supported: 'Not supported', not_applicable: 'Not applicable' }

const label = angle => (ANGLE_LABEL.find(([k]) => k === angle) || [])[1] || 'this capability'

/** Plain words for a reason code, specific to the angle where it matters; a gap's text includes the fix. */
export function reasonText(code, angle) {
  const a = label(angle)
  switch (code) {
    case 'evidence': return `${a} evidence was recorded in this period.`
    case 'no_activity': return 'No activity in this period, so there was nothing to cover.'
    case 'no_evidence': return `Configured, but no ${a.toLowerCase()} evidence was recorded in this period. Check that traffic reaches it and the connection is working.`
    case 'off': return `${a} is switched off. Fix: turn it on in the application or workspace settings.`
    case 'bypass_recorded': return `Traffic that bypassed ${a.toLowerCase()} was recorded. Fix: route the traffic through the proxy or SDK so it is covered.`
    case 'not_configured': return `${a} is not configured. Fix: set it up for this application.`
    case 'provider_unsupported': return `The provider this application uses does not support ${a.toLowerCase()}, so it cannot be covered.`
    case 'loop_not_visible': return `${a} cannot see the agent loop in this integration mode, so it cannot be measured.`
    case 'guard_not_visible': return `The guard cannot see this traffic in this integration mode, so it cannot be measured.`
    case 'observe_only': return OBSERVE_ONLY_REASON
    case 'incomplete': return `${a} evidence is incomplete for this period. Fix: check that every instance reports it.`
    case 'not_applicable': return `${a} does not apply to this kind of item.`
    default: return 'No further detail is available for this result.'
  }
}

const pctOf = t => {
  const gap = Number(t.gap) || 0, covered = Number(t.covered) || 0
  let n = Math.round(Number(t.pct) || 0)
  if (gap > 0) n = Math.min(99, n)
  if (covered > 0) n = Math.max(1, n)
  return `${n}%`
}

/** "12 of 18 (67%)", "No data", with " · N not supported" when some cells could not be covered. */
export function totalText(t) {
  const ns = t && Number(t.not_supported) > 0 ? ` · ${t.not_supported} not supported` : ''
  if (!t || t.status !== 'ok') return `No data${ns}`
  const covered = Number(t.covered) || 0
  return `${covered} of ${covered + (Number(t.gap) || 0)} (${pctOf(t)})${ns}`
}

const cellOf = (cells, angle, lbl) => {
  const c = (cells && cells[angle]) || {}
  const state = Object.prototype.hasOwnProperty.call(STATE_LABEL, c.state) ? c.state : 'not_applicable'
  const reason = typeof c.reason === 'string' ? c.reason : (state === 'not_applicable' ? 'not_applicable' : '')
  return { angle, label: lbl, state, stateLabel: STATE_LABEL[state], reason, reasonText: reasonText(reason, angle) }
}

/** One row per subject, cells in angle order; anything missing or unknown reads Not applicable. */
export function matrixRows(payload) {
  const subjects = payload && Array.isArray(payload.subjects) ? payload.subjects : []
  return subjects.filter(s => s && typeof s === 'object').map(s => ({
    kind: s.kind ?? '', id: s.id ?? '', application_id: s.application_id ?? '', application_name: s.application_name ?? '',
    mode: s.mode ?? '', department: s.department ?? '', environment: s.environment ?? '',
    cells: ANGLE_LABEL.map(([k, l]) => cellOf(s.cells, k, l)),
  }))
}

/** One sentence on an angle's trend. */
export function trendSummary(trend, angle) {
  const pts = (Array.isArray(trend) ? trend : []).filter(r => r && r.angle === angle && r.day && Number.isFinite(r.pct))
    .sort((a, b) => String(a.day).localeCompare(String(b.day)))
  if (pts.length < 2) return 'No trend yet'
  const first = pts[0], last = pts[pts.length - 1]
  const span = Math.round((Date.parse(last.day) - Date.parse(first.day)) / 86400000)
  const diff = Math.round(last.pct - first.pct)
  if (!Number.isFinite(span) || span <= 0) return 'No trend yet'
  const over = `over ${span} day${span === 1 ? '' : 's'}`
  if (diff === 0) return `No change ${over}`
  const n = Math.abs(diff)
  return `${diff > 0 ? 'Up' : 'Down'} ${n} point${n === 1 ? '' : 's'} ${over}`
}

/** Dropdown options for the three filters, from the subjects the server returned. */
export function filterOptions(payload) {
  const subjects = payload && Array.isArray(payload.subjects) ? payload.subjects : []
  const apps = new Map(), modes = new Set(), depts = new Set()
  for (const s of subjects) {
    if (!s) continue
    if (s.application_id) apps.set(s.application_id, s.application_name || s.application_id)
    if (s.mode) modes.add(s.mode)
    if (s.department) depts.add(s.department)
  }
  return {
    application: [...apps].map(([value, lbl]) => ({ value, label: lbl })).sort((a, b) => a.label.localeCompare(b.label)),
    mode: [...modes].sort(), department: [...depts].sort(),
  }
}
