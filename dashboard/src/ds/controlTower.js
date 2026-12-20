// View model of the Control tower (the org roll-up page, local and shared). Pure (node --test). The server decides every
// status (and `configured`, Rust's "this signal is green only because nothing is set up"); this file only groups the
// answer, words it, and says where each number, signal and alert leads. It never decides a status.
import { statusInfo, signalRows, usd, viewPath } from './monitorView.js'

// Which reads one load of the Control tower makes. The roll-up and the platform strip are the headline and are read on every
// load. The insights (causes, savings, change feed) are heavier and change slowly: they
// are read on the first load, a window change, a manual Refresh and every FULL_EVERY-th background poll, not on each poll.
// Access hygiene (no MFA, never signed in) is no longer read here: the same counts are the strip of Admin > Users.
export const FULL_EVERY = 5
export function rollupReads({ win, full }) {
  const reads = [{ key: 'view', path: viewPath('org', null, win) }, { key: 'platform', path: '/api/platform/status' }]
  if (full) reads.push({ key: 'insights', path: `/api/monitor/insights?window=${encodeURIComponent(win)}` })
  return reads
}
/** A load is full on the first load (poll 0), after a manual Refresh or window change (`manual`), and every FULL_EVERY-th poll. */
export const isFullLoad = (poll, manual) => !!manual || poll === 0 || poll % FULL_EVERY === 0

const enc = encodeURIComponent
const RANK = { green: 0, unknown: 1, amber: 2, red: 3 }
const usersFilter = (filters, sort) => `table.users.filters=${enc(JSON.stringify(filters))}${sort ? `&table.users.sort=${enc(sort)}` : ''}`
const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`

/** Every page the Control tower can lead to, for one mode ('local' | 'shared'). `win` is the monitor window (24h, 7d,
 *  30d: also the Runs page's window ids); `ws` the workspace a shared install's links open (the worst one), or null
 *  (the links then fall back to the account console). Local links are root paths; shared links /w/<ws>/... and /account/... */
export function drillTargets({ mode = 'local', win = '7d', ws = null } = {}) {
  const w = enc(win)
  if (mode !== 'shared') {
    return {
      runs: `/runs?window=${w}`, runsFailed: `/runs?outcome=failed&window=${w}`, runsDenied: `/runs?outcome=blocked&window=${w}`,
      guard: '/guard', privacy: '/settings/privacy', privacyRequests: '/settings/privacy/custody', changes: '/settings/audit/changes',
      budget: '/admin/budgets', applications: '/connect/applications', sources: '/connect/sources', controlTower: '/control-tower', agents: '/connect/applications', evaluation: '/quality',
      identity: '/admin/users', savings: '/cost/savings', cost: '/cost', platform: '/settings/configuration', telemetry: '/settings/telemetry',
      users: '/admin/users',
      usersAdmins: `/admin/users?${usersFilter({ role: 'admin', status: 'active' })}`,
      usersNoMfa: `/admin/users?${usersFilter({ mfaText: 'Off', status: 'active' })}`,
      usersNever: `/admin/users?${usersFilter({ signedIn: 'never' })}`,
      usersDisabledKeys: `/admin/users?${usersFilter({ status: 'disabled' }, 'credentials:desc')}`,
    }
  }
  const at = (p, fallback) => (ws ? `/w/${enc(ws)}/${p}` : fallback)
  const wsList = '/account/workspaces'
  return {
    runs: at(`runs?window=${w}`, wsList), runsFailed: at(`runs?outcome=failed&window=${w}`, wsList),
    runsDenied: at(`runs?outcome=blocked&window=${w}`, wsList), guard: at('guard', wsList),
    privacy: '/account/audit', privacyRequests: '/account/audit', changes: '/account/audit', budget: '/account/cost',
    applications: at('connect/applications', wsList), sources: at('connect/sources', wsList), controlTower: '/account/monitor', agents: '/account/agents', evaluation: at('quality', wsList),
    identity: '/account/users', savings: '/account/cost', cost: '/account/cost', platform: '/account/settings', telemetry: '/account/settings',
    users: '/account/users',
    usersAdmins: `/account/users?${usersFilter({ role: 'admin', status: 'active' })}`,
    usersNoMfa: `/account/users?${usersFilter({ mfaText: 'Off', status: 'active' })}`,
    usersNever: `/account/users?${usersFilter({ signedIn: 'never' })}`,
    usersDisabledKeys: `/account/users?${usersFilter({ status: 'disabled' }, 'credentials:desc')}`,
  }
}

/** The shared-mode workspace the drill links open: the worst-status one (red, then amber), else the first. */
export function pickWorkspace(view) {
  const list = Array.isArray(view && view.workspaces) ? view.workspaces : []
  const rank = (s) => (Object.prototype.hasOwnProperty.call(RANK, s) ? RANK[s] : 1)
  const best = [...list].sort((a, b) => rank(b.status) - rank(a.status))[0]
  return best ? best.id : null
}

// What each not-set-up signal gives you, and where to set it up (a key of drillTargets).
const SETUP = {
  budget: { label: 'Budget', gain: 'Set a monthly limit and get a warning at 80% before you overspend.', action: 'Set a budget', to: 'budget' },
  applications: { label: 'Applications', gain: 'Register an application to see its connection state, runs and drift in one place.', action: 'Register an application', to: 'applications' },
  agents: { label: 'Agents', gain: 'Register the agents you expect so you are told when one stops reporting.', action: 'Register agents', to: 'agents' },
  evaluation: { label: 'Evaluation', gain: 'Run an evaluation to catch quality regressions before your users do.', action: 'Set up evaluation', to: 'evaluation' },
}

// The primary button of a signal that needs attention: its text from the figures, and the page that explains it.
function attentionAction(key, reason, f, t) {
  const n = (v) => (Number.isFinite(v) ? v : 0)
  switch (key) {
    case 'runs': return n(f.failed_runs) ? { text: `See the ${plural(n(f.failed_runs), 'failed run', 'failed runs')}`, to: t.runsFailed } : { text: 'See the runs', to: t.runs }
    case 'policy':
      if (reason === 'policy_denied' && n(f.denied)) return { text: `See the ${plural(n(f.denied), 'denied call', 'denied calls')}`, to: t.runsDenied }
      return { text: 'Review the guard rules', to: t.guard }
    case 'privacy': return reason === 'reident_pending' ? { text: 'Review the requests', to: t.privacyRequests } : { text: 'See the change', to: t.privacy }
    case 'budget': return { text: 'Open the budget', to: t.budget }
    case 'applications': return { text: 'See the applications', to: t.applications }
    case 'agents': return { text: 'See the agents', to: t.agents }
    case 'evaluation':
      if (String(reason).startsWith('quality_')) return { text: 'See the quality trends', to: t.evaluation ? `${String(t.evaluation).replace(/\/$/, '')}/results` : null }
      return { text: 'See the evaluation runs', to: t.evaluation }
    case 'identity': return { text: 'Review the accounts', to: t.identity }
    case 'conformance': return { text: 'See the applications', to: t.applications }
    default: return { text: 'Open', to: t.runs }
  }
}

/** The signals in three honest groups. attention: red, amber or unknown (a card with the server's plain sentence and a
 *  button to what explains it). healthy: green and set up. notSetUp: green only because nothing is configured
 *  (`configured === false`, Rust's field): never shown as healthy. `target` is a drillTargets() result. */
export function groupSignals(view, target) {
  const t = target || {}
  const f = (view && view.figures) || {}
  const out = { attention: [], healthy: [], notSetUp: [] }
  for (const r of signalRows(view).rows) {
    const sig = view.signals[r.key] || {}
    if (sig.configured === false && r.id === 'green') {
      const s = SETUP[r.key] || { label: r.label, gain: '', action: 'Set up', to: 'applications' }
      out.notSetUp.push({ key: r.key, label: s.label, what: r.explanation, gain: s.gain, action: s.action, to: t[s.to] || null })
    } else if (r.id === 'green') {
      out.healthy.push({ key: r.key, label: r.label, explanation: r.explanation, to: attentionAction(r.key, r.reason, f, t).to || null })
    } else {
      const a = attentionAction(r.key, r.reason, f, t)
      out.attention.push({ key: r.key, label: r.label, id: r.id, shape: r.shape, cls: r.cls, statusLabel: statusInfo(r.id).label, reason: r.reason,
        explanation: r.explanation || 'Some facts are missing, so health is not known.', action: a.text, to: a.to || null })
    }
  }
  out.attention.sort((a, b) => RANK[b.id] - RANK[a.id])
  return out
}

/** The banner: how many things need attention, or all clear (and how many areas are not set up). */
export function verdictLine(view, groups, platformBad = 0) {
  if (!view || !groups) return { title: '', sub: '', tone: 'unknown' }
  const n = groups.attention.length + platformBad
  const idle = groups.notSetUp.length
  const idleText = `${plural(idle, 'area is', 'areas are')} not set up yet, so nothing is watched there.`
  if (n === 0 && view.status === 'unknown') return { title: 'Health is not known', sub: 'Some facts are missing.', tone: 'unknown' }
  if (n === 0) return { title: 'All clear', sub: idle ? idleText : 'Every signal is healthy.', tone: 'green' }
  const red = view.status === 'red' || groups.attention.some((a) => a.id === 'red')
  return { title: `${plural(n, 'thing needs', 'things need')} attention`, sub: idle ? idleText : '', tone: red ? 'red' : 'amber' }
}

/** Dollars from micro-dollars for a tile: '< $0.01' below a cent (never '$0.00' for real spend), '—' when unknown. */
export function spendText(micros) {
  if (!Number.isFinite(micros)) return '—'
  if (micros <= 0) return '$0.00'
  if (micros < 10_000) return '< $0.01'
  return usd(micros)
}

/** A count against the previous window: {text, tone}; null when either side is unknown. */
export function deltaText(now, before, win = '7d') {
  if (!Number.isFinite(now) || !Number.isFinite(before)) return null
  const d = now - before
  const span = { '24h': '24 hours', '7d': '7 days', '30d': '30 days' }[win] || 'window'
  if (d === 0) return { text: `same as the previous ${span}`, tone: 'flat' }
  return { text: `${d > 0 ? '+' : '−'}${Math.abs(d).toLocaleString('en-US')} vs the previous ${span}`, tone: d > 0 ? 'worse' : 'better' }
}

/** Compact counts: 3156630 -> '3.2M'. */
export function compactNumber(n) {
  if (!Number.isFinite(n)) return '—'
  if (n >= 1e9) return `${(n / 1e9).toFixed(1)}B`
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}k`
  return String(n)
}

/** The savings tile: money and share when compression saved something, else the honest 'no savings yet'. */
export function savingsTile(sv) {
  if (!sv || !Number.isFinite(sv.tokens_saved)) return { value: '—', sub: 'Savings are not available.', none: true }
  if (sv.tokens_saved <= 0 && !(sv.usd_saved > 0)) return { value: 'No savings yet', sub: 'Compression is passing requests through.', none: true }
  const all = sv.tokens_saved + (sv.input_tokens || 0)
  const pct = all > 0 ? (sv.tokens_saved * 100) / all : 0
  const share = pct > 0 ? ` · ${pct < 0.1 ? '< 0.1' : pct.toFixed(1)}% of input` : ''
  return { value: sv.usd_saved >= 0.01 ? `$${sv.usd_saved.toFixed(2)}` : '< $0.01', sub: `${compactNumber(sv.tokens_saved)} tokens saved${share}`, none: false }
}

/** The top causes under the failed-runs and denied-calls cards; each is a link to the Runs page for exactly those runs. */
export function causeRows(insights, target, mode = 'local') {
  const t = target || {}
  const failed = ((insights && insights.failed) || []).map((c) => ({ key: `${c.client}:${c.model}`, text: `${c.client} · ${c.model}`,
    count: `${plural(c.runs, 'run', 'runs')}, ${plural(c.errors, 'error', 'errors')}`,
    to: t.runsFailed ? `${t.runsFailed}${c.client && c.client !== 'unknown' ? `&client=${enc(c.client)}` : ''}` : null }))
  const base = mode === 'shared' && t.runs ? t.runs.split('/runs')[0] : ''
  const denied = ((insights && insights.denied) || []).map((c) => ({ key: c.run_id, text: `${c.client} run ${String(c.run_id).slice(0, 8)}`,
    denied: c.denied, count: plural(c.denied, 'denied call', 'denied calls'), to: t.runs ? `${base}/runs/${c.run_id}` : null }))
  const total = insights ? insights.denied_total : 0
  const note = total > 0 && denied.length
    ? `${denied[0].denied} of the ${total} denied calls came from one run; ${plural(insights.denied_runs, 'run', 'runs')} had any. The guard records the count, not the rule.` : ''
  return { failed, denied, deniedNote: note }
}

// Platform health (the existing GET /api/platform/status, reduced on the server): one row per thing that can silently
// break. ok: working; bad: needs attention; off: switched off by the owner (neither a pass nor a problem); unknown: not reported.
export function platformRows(p, target) {
  const t = target || {}
  if (!p || !p.proxy) return { rows: [], bad: 0, reachable: null }
  if (p.execution_mode === 'embedded') return { rows: [{ id: 'proxy', label: 'Proxy', state: 'off', text: 'Not used in embedded mode' }], bad: 0, reachable: null }
  const open = { to: t.platform || null, action: 'Open platform settings' }
  if (!p.proxy.reachable) {
    return { rows: [{ id: 'proxy', label: 'Proxy reachable', state: 'bad', text: 'The proxy did not answer the dashboard. Nothing else about the platform can be checked until it does.', ...open }], bad: 1, reachable: false }
  }
  const rows = [{ id: 'proxy', label: 'Proxy reachable', state: 'ok', text: 'Answering' }]
  const cm = p.proxy.core_build_match
  rows.push(cm === true ? { id: 'core', label: 'Proxy is up to date', state: 'ok', text: 'Running the same version as the install' }
    : cm === false ? { id: 'core', label: 'Proxy is up to date', state: 'bad', text: 'The proxy is running an older version than the install. Restart it to pick up the update.', ...open }
      : { id: 'core', label: 'Proxy is up to date', state: 'unknown', text: 'Not reported' })
  const pol = p.policy || {}
  if (pol.state === 'unavailable') rows.push({ id: 'policy', label: 'Database and rules loaded', state: pol.guard_enabled === false ? 'off' : 'unknown', text: pol.guard_enabled === false ? 'Guard is switched off' : 'Not reported' })
  else if (pol.rules_error || pol.load_failures || pol.state === 'stale' || pol.rules_loaded === false) {
    rows.push({ id: 'policy', label: 'Database and rules loaded', state: 'bad', ...open,
      text: pol.rules_loaded === false ? 'No guard rules are loaded.' : pol.rules_error || pol.load_failures ? 'Some rules or settings failed to load from the database.' : 'The last load of rules and settings is old.' })
  } else {
    const a = pol.loaded_age_s
    rows.push({ id: 'policy', label: 'Database and rules loaded', state: 'ok', text: a != null ? `Loaded ${a < 90 ? `${a} s` : `${Math.round(a / 60)} min`} ago` : 'Loaded at start-up' })
  }
  const up = p.upstreams
  if (!up) rows.push({ id: 'upstreams', label: 'Upstream providers', state: 'unknown', text: 'Not reported' })
  else {
    const tripped = (up.rows || []).filter((u) => u.enabled && u.circuit && u.circuit !== 'closed')
    const live = (up.rows || []).filter((u) => u.enabled && u.key_configured)
    if (tripped.length) rows.push({ id: 'upstreams', label: 'Upstream providers', state: 'bad', ...open,
      text: `${tripped.map((u) => u.id).join(', ')} ${tripped.length === 1 ? 'has a tripped circuit breaker, so requests to it are' : 'have tripped circuit breakers, so requests to them are'} being refused.` })
    else rows.push({ id: 'upstreams', label: 'Upstream providers', state: 'ok', text: live.length ? `${live.map((u) => u.id).join(', ')}: circuits closed` : 'No provider key is set yet' })
  }
  const tel = p.telemetry
  const telOpen = { to: t.telemetry || null, action: 'Open telemetry settings' }
  if (!tel) rows.push({ id: 'telemetry', label: 'Telemetry export', state: 'unknown', text: 'Not reported' })
  else if (tel.export_enabled && tel.export_available === false) rows.push({ id: 'telemetry', label: 'Telemetry export', state: 'bad', text: 'Export is switched on but the exporter is not available.', ...telOpen })
  else if (tel.breaker && tel.breaker !== 'closed') rows.push({ id: 'telemetry', label: 'Telemetry export', state: 'bad', text: 'The readiness breaker is not closed, so records may be dropped.', ...telOpen })
  else rows.push({ id: 'telemetry', label: 'Telemetry export', state: tel.export_enabled ? 'ok' : 'off', text: tel.export_enabled ? 'Exporting' : 'Switched off' })
  const cp = p.checkpoint
  if (!cp) rows.push({ id: 'checkpoint', label: 'Checkpoint store', state: 'unknown', text: 'Not reported' })
  else if (!cp.enabled) rows.push({ id: 'checkpoint', label: 'Checkpoint store', state: 'off', text: 'Switched off' })
  else if (cp.flush_errors || cp.load_errors) {
    const bits = [cp.flush_errors ? plural(cp.flush_errors, 'write error', 'write errors') : '', cp.load_errors ? plural(cp.load_errors, 'read error', 'read errors') : ''].filter(Boolean)
    rows.push({ id: 'checkpoint', label: 'Checkpoint store', state: 'bad', text: `${bits.join(' and ')}: a restart may lose cache pins.`, ...open })
  } else rows.push({ id: 'checkpoint', label: 'Checkpoint store', state: 'ok', text: cp.dirty ? `${cp.dirty} waiting to be written` : 'Saved' })
  const rec = p.recording || {}
  if (rec.state === 'stale' || rec.errors) rows.push({ id: 'recording', label: 'Recording', state: 'bad', ...open,
    text: rec.quarantined ? `${plural(rec.quarantined, 'record is', 'records are')} quarantined.` : 'The recording backlog is old or its index is invalid, so runs may be missing.' })
  else if (rec.state === 'measured') rows.push({ id: 'recording', label: 'Recording', state: 'ok', text: `Backlog ${rec.backlog == null ? 'unknown' : rec.backlog}` })
  if (Number.isFinite(p.notices) && p.notices > 0) rows.push({ id: 'notices', label: 'Proxy notices', state: 'bad', text: `${plural(p.notices, 'notice', 'notices')} from the proxy.`, ...open })
  return { rows, bad: rows.filter((r) => r.state === 'bad').length, reachable: true }
}

const ACTION_TEXT = { user_create: 'created an account', user_update: 'changed an account', user_delete: 'removed an account', user_password_reset: 'reset a password',
  mfa_reset: 'reset MFA', mfa_enrolled: 'set up MFA', instance_setting_change: 'changed a setting' }
const agoText = (iso, now) => {
  const mins = iso ? Math.max(0, Math.round((now - Date.parse(iso)) / 60000)) : NaN
  if (Number.isNaN(mins)) return ''
  return mins < 60 ? `${mins} min ago` : mins < 2880 ? `${Math.round(mins / 60)} h ago` : `${Math.round(mins / 1440)} days ago`
}

/** The what-changed feed: whitelisted fields only (who, what, which object, when), a sentence each, leading to the change log. */
export function changeFeed(changes, target, now = Date.now()) {
  return (Array.isArray(changes) ? changes : []).slice(0, 8).map((c) => ({ key: String(c.id),
    text: `${c.actor || 'someone'} ${ACTION_TEXT[c.action] || String(c.action || 'changed something').replaceAll('_', ' ')}${c.subject ? `: ${c.subject}` : ''}`,
    when: agoText(c.when, now), to: (target || {}).changes || null }))
}

// The page an alert's rule is about (an alert's subject is often the whole install, which has no page of its own).
const ALERT_PAGE = { privacy_mode_changed: 'privacy', budget_threshold: 'budget', credential_expiring: 'identity', delegated_admin_changed: 'identity',
  evaluation_gate_failed: 'evaluation', capability_degraded: 'evaluation', quality_degraded: 'evaluation', repeated_would_deny: 'guard', application_stale: 'applications' }

/** A quality alert's subject id is `workspace:agent:metric` (agent `all` = the whole workspace; a long or odd one is cut and hashed).
 *  The evidence is that metric's trend on Quality > Results. */
export function metricAlertHref(subject, mode = 'local') {
  const parts = String((subject && subject.id) || '').split(':')
  if (parts.length < 3) return null
  const [ws, agent, metric] = parts
  const q = new URLSearchParams({ metric })
  if (agent && agent !== 'all' && parts.length === 3) q.set('agent', agent)
  return `${mode === 'shared' && ws ? `/w/${enc(ws)}` : ''}/quality/results?${q.toString()}`
}

/** Where an alert leads: an application, workspace or department subject to its page, else the page of the rule's topic. */
export function alertTarget(alert, target, mode = 'local') {
  const t = target || {}
  const subj = (alert && alert.subject) || {}
  if (subj.kind === 'metric') return metricAlertHref(subj, mode) || t.evaluation || t.runs || null
  if (mode === 'shared') {
    if (subj.kind === 'workspace' && subj.id) return `/w/${enc(subj.id)}/monitor`
    if (subj.kind === 'department' && subj.id) return `/account/departments/${enc(subj.id)}/monitor`
    if (subj.kind === 'application' && subj.id && t.applications) return t.applications
  } else if (subj.kind === 'application' && subj.id) return `/connect/applications?application=${enc(subj.id)}`
  return t[ALERT_PAGE[alert && alert.rule]] || t.runs || null
}

/** Statuses of the banner and cards: tone -> classes (always paired with a shape and words, never colour alone). */
export const TONE = {
  green: { shape: '●', cls: 'border-emerald-400/30 border-l-emerald-400 bg-emerald-400/10 text-emerald-200', badge: 'border-emerald-400/50 bg-emerald-400/15 text-emerald-300' },
  amber: { shape: '▲', cls: 'border-amber-400/40 border-l-amber-400 bg-amber-400/10 text-amber-200', badge: 'border-amber-400/50 bg-amber-400/15 text-amber-300' },
  red: { shape: '■', cls: 'border-red-400/40 border-l-red-400 bg-red-400/10 text-red-200', badge: 'border-red-400/50 bg-red-400/15 text-red-300' },
  unknown: { shape: '◌', cls: 'border-white/20 border-l-gray-400 bg-white/5 text-gray-200', badge: 'border-white/30 bg-white/10 text-gray-300' },
}
