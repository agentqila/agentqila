// Enforcement coverage page: pure helpers. The server (Rust cc-observe::coverage) decides every figure, every status and the honest
// "no traffic" / "not measured" cases; this only words them. Nothing here computes a percentage, a trend or a limit, and nothing turns a
// missing figure into a zero or into 100%.

export const COVERAGE_PATH = '/governance/coverage'
export const DAY_CHOICES = [7, 30, 90]
export const DEFAULT_DAYS = 30

/** The name of a group: calls recorded with no application are a visible group of their own (key ''), never dropped or blank. */
export const groupName = g => (g && (g.name || g.key)) || 'Calls with no application'

/** { text, tone } of a group's status chip. Statuses come from the server: meets | below | no_target | no_traffic. */
export function statusChip(g) {
  switch (g && g.status) {
    case 'meets': return { text: 'Meets target', tone: 'ok' }
    case 'below': return { text: 'Below target', tone: 'bad' }
    case 'no_traffic': return { text: 'No traffic', tone: 'plain' }
    case 'no_target': return { text: 'No target set', tone: 'plain' }
    default: return { text: 'Unknown', tone: 'plain' }
  }
}

/** The coverage figure in words: a percentage, or "No traffic" (never 0% or 100% for nothing). */
export function pctText(v) {
  return typeof v === 'number' && Number.isFinite(v) ? `${v.toFixed(1)}%` : 'No traffic'
}

/** The bypass count in words: the count where the egress tripwire is watching, else "Not measured" (never zero). */
export function bypassText(g) {
  const b = g && g.bypass
  if (!b || !b.measured) return 'Not measured'
  return String(b.count == null ? 0 : b.count)
}

/** Why bypass is not measured, from the server's own note. */
export const bypassNote = g => (g && g.bypass && !g.bypass.measured && g.bypass.note) || ''

/** Week-over-week change in words, or '' when the server has no figure for both weeks. */
export function wowText(g) {
  const v = g && g.week_over_week
  if (typeof v !== 'number') return ''
  if (v === 0) return 'Unchanged on the week before'
  return `${v > 0 ? 'Up' : 'Down'} ${Math.abs(v).toFixed(1)} points on the week before`
}

/** Groups worst first: below target, then lowest coverage; no traffic last. Never mutates. */
export function sortGroups(groups) {
  const rank = g => (g.status === 'below' ? 0 : g.status === 'no_traffic' ? 3 : 1)
  return [...(groups || [])].sort((a, b) => rank(a) - rank(b)
    || (typeof a.coverage_pct === 'number' ? a.coverage_pct : 101) - (typeof b.coverage_pct === 'number' ? b.coverage_pct : 101)
    || groupName(a).localeCompare(groupName(b)))
}

/** The daily coverage points for a sparkline: [{day, pct}] for days that had calls (a day without calls is a gap, not a zero). */
export function trendPoints(g) {
  return ((g && g.series) || []).filter(s => typeof s.coverage_pct === 'number').map(s => ({ day: s.day, pct: s.coverage_pct }))
}

/** One sentence that stands in for the sparkline (screen readers and the table fallback). */
export function trendSummary(g) {
  const p = trendPoints(g)
  if (p.length < 2) return 'Not enough days with calls for a trend.'
  return `${p.length} days with calls, from ${pctText(p[0].pct)} on ${p[0].day} to ${pctText(p[p.length - 1].pct)} on ${p[p.length - 1].day}.`
}

/** The target in words, or '' when none. */
export function targetLine(g) {
  const t = g && g.target
  if (!t) return ''
  return `Target ${t.target_pct}% · alerts ${t.alerts_on ? 'on' : 'off'} · evaluated on days with at least ${t.min_calls} calls`
}

/** The worded breakdown rows of one group: [{kind, label, count}] with the bypass row "Not measured" when it is. */
export function breakdownRows(g) {
  const k = (g && g.breakdown && g.breakdown.by_kind) || {}
  const names = { bypass: 'Bypassed governance', degraded: 'Governance unavailable (ran fail-open)', unsigned: 'Not attributable to a verified identity', unknown: 'Could not be classified' }
  return ['bypass', 'degraded', 'unsigned', 'unknown'].map(kind => ({ kind, label: names[kind], count: kind === 'bypass' ? bypassText(g) : String(k[kind] == null ? 0 : k[kind]) }))
}

/** The nodes behind a bucket: [{bucket, label, count}], largest first, from the server's by_label. */
export function labelRows(g) {
  const by = (g && g.breakdown && g.breakdown.by_label) || {}
  return Object.entries(by).flatMap(([bucket, labels]) => Object.entries(labels).map(([label, count]) => ({ bucket, label, count })))
    .sort((a, b) => b.count - a.count || a.label.localeCompare(b.label))
}

/** The state the page shows for an answer: what was refused or failed, in words and with whether a retry makes sense. */
export function failureView(status, data) {
  const e = data && data.error
  if (status === 404 && e === 'coverage_disabled') return { kind: 'disabled', title: 'Enforcement coverage is switched off', body: 'An administrator turned the feature off for this install or workspace. Nothing else changes; turn it on again under Admin > Features.', retry: false }
  if (status === 404 && e === 'application_not_found') return { kind: 'missing', title: 'No such application in this workspace', body: 'It may have been removed, or it belongs to another workspace.', retry: false }
  if (status === 401 || status === 403) return { kind: 'denied', title: 'You cannot see coverage here', body: 'Ask an administrator for read access to this workspace.', retry: false }
  return { kind: 'error', title: 'Coverage could not be loaded', body: 'The read failed. Nothing was changed.', retry: true }
}

/** The body of a target change from the form; the server (Rust) validates every bound and answers with the codes. */
export function targetBody(form) {
  const num = v => (v === '' || v == null ? undefined : Number(v))
  const out = { scope_kind: form.scope_kind, scope_id: form.scope_id, target_pct: num(form.target_pct), alerts_on: !!form.alerts_on }
  for (const k of ['min_calls', 'window_days', 'margin_pct']) { const v = num(form[k]); if (v !== undefined) out[k] = v }
  return out
}

/** A refusal code from the server in words. */
export function errorWords(errors) {
  const W = { out_of_range: 'is out of range', invalid: 'is not valid', not_this_workspace: 'is not this workspace', unknown_application: 'is not an application of this workspace', org_scope_unavailable: 'cannot be set here' }
  const F = { target_pct: 'Target', min_calls: 'Minimum calls per day', window_days: 'Days below target before an alert', margin_pct: 'Margin to clear', alerts_on: 'Alerts', scope_kind: 'Scope', scope_id: 'Scope' }
  return (errors || []).map(e => `${F[e.field] || e.field} ${W[e.code] || e.code}`).join('; ') || 'The target was refused.'
}
