// View model of the D-E2 monitoring roll-ups (Control tower, Department / Workspace / Application Monitor). Pure (node
// --test). The server computes every status, reason and alert in Rust; this file only maps them to what is drawn:
// status as shape + colour + text, the freshness badge, drill-down routes, and the dropdown options (from the server's
// /api/monitor/options, itself Rust's closed lists). It never decides a status: an unknown value reads as Unknown.

const STATUS = {
  green: { label: 'Healthy', shape: '●', cls: 'border-emerald-400/30 text-emerald-300', rank: 0 },
  unknown: { label: 'Unknown', shape: '◌', cls: 'border-white/20 text-gray-400', rank: 1 },
  amber: { label: 'Attention', shape: '▲', cls: 'border-amber-400/40 text-amber-300', rank: 2 },
  red: { label: 'Action needed', shape: '■', cls: 'border-red-400/40 text-red-300', rank: 3 },
}

/** {id, label, shape, cls, aria} of a roll-up status; anything not in the closed list reads as Unknown. */
export function statusInfo(status, reason, explanation) {
  const id = Object.prototype.hasOwnProperty.call(STATUS, status) ? status : 'unknown'
  const s = STATUS[id]
  const why = typeof explanation === 'string' && explanation ? ` — ${explanation}` : ''
  return { id, label: s.label, shape: s.shape, cls: s.cls, reason: typeof reason === 'string' ? reason : 'facts_missing',
    aria: `${s.label}${why}` }
}

const FRESH = {
  fresh: { label: 'Fresh', cls: 'border-emerald-400/30 text-emerald-300' },
  aging: { label: 'Aging', cls: 'border-amber-400/40 text-amber-300' },
  stale: { label: 'Stale', cls: 'border-red-400/40 text-red-300' },
  unknown: { label: 'Unknown age', cls: 'border-white/20 text-gray-400' },
}

/** The freshness badge of a roll-up: label, class and a tooltip with the as-of time (UTC) and age. */
export function freshnessBadge(view) {
  const f = view && Object.prototype.hasOwnProperty.call(FRESH, view.freshness) ? view.freshness : 'unknown'
  const asOf = view && Number.isFinite(view.as_of) ? new Date(view.as_of * 1000).toISOString().slice(11, 19) + ' UTC' : ''
  const age = view && Number.isFinite(view.facts_age_s) ? `${view.facts_age_s}s old` : ''
  const stale = view && view.cache_stale ? 'served from the last good answer' : ''
  return { id: f, ...FRESH[f], title: ['as of ' + (asOf || 'unknown'), age, stale].filter(Boolean).join(' · ') }
}

/** API route of a drill link (`/api/monitor/workspaces/ws_x`) -> the dashboard page that renders it. */
export function drillPage(api, local = false) {
  if (typeof api !== 'string') return null
  let m = api.match(/^\/api\/monitor\/departments\/([A-Za-z0-9_.:-]{1,64})$/)
  if (m) return `/account/departments/${encodeURIComponent(m[1])}/monitor`
  m = api.match(/^\/api\/monitor\/workspaces\/(ws_[A-Za-z0-9_]{1,45})$/)
  if (m) return `/w/${m[1]}/monitor`
  if (api === '/api/monitor/org') return local ? '/control-tower' : '/account/monitor'
  return null
}

/** The page of an application drill link, filled with its workspace. */
export function applicationPage(appId, ws) {
  if (!appId || !ws) return null
  return `/w/${encodeURIComponent(ws)}/connect/applications?application=${encodeURIComponent(appId)}`
}

const SIGNAL_LABELS = { budget: 'Budget', runs: 'Runs', applications: 'Applications', agents: 'Agents', policy: 'Policy',
  evaluation: 'Evaluation', privacy: 'Privacy', identity: 'Identity', conformance: 'Department policy' }

/** Signal rows in the server's order (Rust's SIGNALS), each with its status info; not-reported signals listed apart. */
export function signalRows(view) {
  const sig = (view && view.signals) || {}
  const rows = Object.keys(sig).map((k) => ({ key: k,
    ...statusInfo(sig[k] && sig[k].status, sig[k] && sig[k].reason, sig[k] && sig[k].explanation),
    status: statusInfo(sig[k] && sig[k].status).label, label: SIGNAL_LABELS[k] || k,
    explanation: (sig[k] && sig[k].explanation) || '' }))
  const missing = (Array.isArray(view && view.not_reported) ? view.not_reported : []).map((k) => SIGNAL_LABELS[k] || k)
  return { rows, notReported: missing }
}

const STATE_LABELS = { awaiting_connection: 'Awaiting connection', connected: 'Connected', first_run_captured: 'First run captured',
  delayed: 'Delayed', stale: 'Stale', disabled: 'Disabled', unknown: 'Unknown' }
const STATE_ORDER = ['awaiting_connection', 'connected', 'first_run_captured', 'delayed', 'stale', 'disabled', 'unknown']

/** Applications by integration state, in a fixed order, zero counts kept so the row never reflows. */
export function stateCounts(view) {
  const c = (view && view.application_states) || {}
  return STATE_ORDER.map((s) => ({ key: s, label: STATE_LABELS[s], count: Number.isFinite(c[s]) ? c[s] : 0 }))
}

export const stateLabel = (s) => STATE_LABELS[s] || 'Unknown'

/** Micro-dollars as `$1,234.56`; null when the figure is not known (never shown as $0). */
export function usd(micros) {
  if (!Number.isFinite(micros)) return null
  return '$' + (micros / 1e6).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

/** Budget burn as text: '$9.00 of $10.00 (90%) · forecast $12.00', or 'no budget'. */
export function burnText(f) {
  if (!f) return ''
  const spent = usd(f.spent_micros) || '—'
  if (!Number.isFinite(f.limit_micros) || f.limit_micros <= 0) return `${spent} · no budget`
  const pct = Math.floor((f.spent_micros * 100) / f.limit_micros)
  const fc = Number.isFinite(f.forecast_micros) ? ` · forecast ${usd(f.forecast_micros)}` : ''
  return `${spent} of ${usd(f.limit_micros)} (${pct}%)${fc}`
}

/** Failure rate text: '3 of 20 failed (15.0%)'. */
export function runsText(f) {
  if (!f || !Number.isFinite(f.runs)) return ''
  if (f.runs === 0) return 'no runs'
  return `${f.failed_runs} of ${f.runs} failed (${((f.failed_runs * 100) / f.runs).toFixed(1)}%)`
}

/** Person-level figures, or the withheld note when the aggregate-only floor is not met. */
export function peopleText(p) {
  if (!p) return ''
  if (p.withheld) return 'Withheld: fewer people than the aggregate-only floor'
  return `${p.members} members · ${p.disabled_identities} disabled · ${p.expiring_tokens} tokens expiring in 7 days`
}

/** Dropdown options from the server's closed lists (Rust): windows, severities. Fallbacks only label what came back. */
export function filterOptions(options) {
  const windows = Array.isArray(options && options.windows) ? options.windows : ['7d']
  const sev = Array.isArray(options && options.severities) ? options.severities : []
  const W = { '24h': 'Last 24 hours', '7d': 'Last 7 days', '30d': 'Last 30 days' }
  return { windows: windows.map((w) => ({ value: w, label: W[w] || w })),
    severities: [{ value: '', label: 'All severities' }, ...sev.map((s) => ({ value: s, label: s[0].toUpperCase() + s.slice(1) }))] }
}

const SEV = { critical: { shape: '■', cls: 'text-red-300' }, warning: { shape: '▲', cls: 'text-amber-300' },
  info: { shape: '●', cls: 'text-sky-300' } }

/** Alert rows: severity shape and colour, the rule as text, the subject, and the drill page of the subject. */
export function alertRows(alerts, ws, local = false) {
  return (Array.isArray(alerts) ? alerts : []).map((a, i) => {
    const s = SEV[a && a.severity] || SEV.info
    const subj = (a && a.subject) || {}
    let to = null
    if (subj.kind === 'workspace') to = `/w/${encodeURIComponent(subj.id)}/monitor`
    else if (subj.kind === 'department') to = `/account/departments/${encodeURIComponent(subj.id)}/monitor`
    else if (subj.kind === 'application' && ws) to = applicationPage(subj.id, ws)
    else if (subj.kind === 'org') to = local ? '/control-tower' : '/account/monitor'
    return { key: `${a && a.rule}:${subj.kind}:${subj.id}:${i}`, severity: (a && a.severity) || 'info', ...s,
      rule: String((a && a.rule) || '').replaceAll('_', ' '), subject: `${subj.kind || ''} ${subj.id || ''}`.trim(),
      explanation: (a && a.explanation) || '', to }
  })
}

/** The API path of a level's view. */
// Local mode (one workspace): the org roll-up collapsed to that workspace. No department or workspace lists, no drill-up,
// no per-mode count; the title is the install's Overview.
export function collapseLocal(view) {
  if (!view) return view
  const { departments, workspaces, drill_up, privacy_modes, ...rest } = view
  return { ...rest, name: 'Actions (this install)' }
}

export function viewPath(level, id, window) {
  const q = window ? `?window=${encodeURIComponent(window)}` : ''
  if (level === 'org') return `/api/monitor/org${q}`
  const seg = { department: 'departments', workspace: 'workspaces', application: 'applications' }[level]
  return seg && id ? `/api/monitor/${seg}/${encodeURIComponent(id)}${q}` : null
}

// Stored alert episodes (the scheduled evaluator, GET /api/monitor/alert-states) for one view: the server already
// limits them to the caller's scope; this keeps the ones of this level and id (org: every row) and says which actions
// each offers. Acknowledge: open only; resolve: open or acknowledged. The server decides who may act (403 otherwise).
export function trackedRows(states, level, id) {
  const rows = Array.isArray(states) ? states : []
  const mine = level === 'org' ? rows : rows.filter(r => r && r.scope_kind === level && r.scope_id === id)
  return mine.filter(r => r && r.state !== 'resolved').map(r => ({
    key: r.alert_key, rule: r.rule, severity: r.severity, state: r.state, subject: `${r.subject_kind} ${r.subject_id}`,
    firstSeen: r.first_seen, lastSeen: r.last_seen, version: r.version,
    actions: [r.state === 'open' ? 'acknowledge' : null, 'resolve'].filter(Boolean),
  }))
}

export const ALERT_ACTIONS = {
  acknowledge: { icon: '✓', label: 'Acknowledge', tip: 'Acknowledge: you have seen it; it stays tracked until it clears or is resolved.' },
  resolve: { icon: '✕', label: 'Resolve', tip: 'Resolve: close it now; it opens again if the rule still raises it on the next evaluation.' },
}
