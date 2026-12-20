// Overview 'Needs attention' items, built ONLY from signals the page already has: the /api/overview payload, the guard
// summary, /api/quality-alerts and the held-request list. Pure; each item carries one action link.
// Identity (ds/attention.js): item.id = `${detector}:${entity}`, never a bare category. An approval is one item per request
// id; a window aggregate (guard blocks, errors, cache misses) names its scope + window ('guard-blocks:ws1:2026-W45'). `evidence`
// is a stable string of the counts that define the occurrence: a Done item reopens when it changes. Cache misses and
// coverage use coarse evidence (a power-of-two bucket, a 10-point band) so ordinary live refreshes do not reopen them.
import { itemId, capEvidence, hash8 } from './attention.js'
const num = (x) => (typeof x === 'number' && Number.isFinite(x) ? x : 0)

const DAY_MS = 864e5
const OPEN_APPROVAL = new Set(['pending_review', 'in_workflow', 'changes_requested'])
export const MAX_APPROVAL_ITEMS = 5

// When a request was submitted, in ms: the 'submitted' event (backend clock is epoch seconds; ISO text is accepted too).
// A row without events (and without submitted_at/created_at) gives null: its age is unknown, so severity falls to medium.
export function submittedMs(r) {
  const ev = (Array.isArray(r && r.events) ? r.events : []).find(e => e && e.action === 'submitted') || (r && r.events && r.events[0])
  const at = ev ? ev.at : (r && (r.submitted_at || r.created_at))
  if (typeof at === 'number' && Number.isFinite(at)) return at < 1e12 ? at * 1000 : at
  const t = typeof at === 'string' ? Date.parse(at) : NaN
  return Number.isFinite(t) ? t : null
}
/** Open requests from GET /api/approvals?view=pending: count and oldest age in days (null when no time is known). */
export function pendingApprovals(list, now = Date.now()) {
  const rows = (list && Array.isArray(list.requests) ? list.requests : []).filter(r => r && (!r.status || OPEN_APPROVAL.has(r.status)))
  const times = rows.map(submittedMs).filter(t => t != null)
  const oldestDays = times.length ? Math.max(0, (now - Math.min(...times)) / DAY_MS) : null
  return { count: rows.length, rows, oldestDays }
}

/** The ISO week of a time, 'YYYY-Www' (UTC): the window of the weekly guard summary. */
export function isoWeekKey(ms) {
  const d = new Date(ms)
  const t = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate()))
  t.setUTCDate(t.getUTCDate() + 4 - (t.getUTCDay() || 7))
  const y = t.getUTCFullYear()
  return `${y}-W${String(Math.ceil(((t - Date.UTC(y, 0, 1)) / DAY_MS + 1) / 7)).padStart(2, '0')}`
}

/** A short stable hash of a list of strings (order-independent), for evidence over many ids. */
export const hashIds = (ids) => hash8([...(Array.isArray(ids) ? ids : [])].map(String).sort().join('|'))

/** A power-of-two bucket of a live counter: drift inside a bucket keeps a Done item done; doubling reopens it. */
const bucket = (n) => Math.floor(Math.log2(Math.max(1, n)))
/** The CLASS of a read error (never its text: it can carry hosts and secrets). */
export function errorClass(text) {
  const t = String(text || '')
  const m = /(?<!\d)([1-5])\d\d(?!\d)/.exec(t)
  if (m) return `http-${m[1]}xx`
  if (/time(d)? ?out/i.test(t)) return 'timeout'
  if (/network|fetch|connect/i.test(t)) return 'network'
  return 'other'
}

const ageDays = (r, now) => { const t = submittedMs(r); return t == null ? null : Math.max(0, (now - t) / DAY_MS) }

export function overviewAttention({ data, guardSummary, alerts, held, approvals, scope = '', window: win = '24h', now = Date.now() } = {}) {
  const items = []
  const sc = String(scope || 'default')
  const week = isoWeekKey(now)
  const d = data && typeof data === 'object' ? data : {}
  const cache = d.cache || {}, ev = d.evaluation || {}, safety = d.safety || {}
  const heldRows = Array.isArray(held) ? held : []
  const heldN = heldRows.length
  // parts: the entity (one or more pieces, each made safe for the key); evidence is capped for storage
  const add = (detector, parts, category, rest) => { const ps = [].concat(parts); items.push({ id: itemId(detector, ...ps), detector, category, entity: ps.join(':'), ...rest, evidence: capEvidence(rest.evidence) }) }

  if (heldN > 0) {
    add('held', [sc], 'Debug', { severity: 'high', evidence: `${heldN}:${hashIds(heldRows.map(h => (h && (h.request_id || h.id)) || ''))}`,
      title: `${heldN} request${heldN === 1 ? ' is' : 's are'} held for debug`, owner: 'Debug session', action: { label: 'Open Debugger', to: '/debug/step' } })
  }

  // Approvals: undefined/null = not read yet (no item); { denied } = not permitted (omitted: not an alert);
  // { error } or no backend connected = an explicit 'unknown' item (never read as all clear).
  if (approvals && approvals.denied) {
    // omitted on purpose
  } else if (approvals && approvals.error) {
    add('approvals-unknown', [sc], 'Approvals', { severity: 'low', evidence: `error:${errorClass(approvals.error)}`, title: 'Pending approvals could not be read', detail: String(approvals.error), owner: 'Approvers', action: { label: 'Open Approvals', to: '/guard/approvals' } })
  } else if (approvals && approvals.backend && approvals.backend.connected === false) {
    add('approvals-unknown', [sc], 'Approvals', { severity: 'low', evidence: 'no-backend', title: 'No approvals backend connected: pending approvals cannot be listed', owner: 'Platform', action: { label: 'Open Approvals', to: '/guard/approvals' } })
  } else if (approvals) {
    const p = pendingApprovals(approvals, now)
    // oldest first (unknown age last), then as listed
    const rows = p.rows.map((r, idx) => ({ r, idx, days: ageDays(r, now), id: r.id != null ? String(r.id) : `row${hash8(`${r.name || ''}|${submittedMs(r)}`)}` }))
      .sort((a, b) => (b.days ?? -1) - (a.days ?? -1) || a.idx - b.idx)
    const sev = (x) => (x.days != null && x.days > 3 ? 'high' : 'medium')
    for (const x of rows.slice(0, MAX_APPROVAL_ITEMS)) {
      const status = x.r.status || 'open'
      add('pending-approvals', [x.id], 'Approvals', { severity: sev(x), evidence: `${status}:${Array.isArray(x.r.events) ? x.r.events.length : 0}`,
        title: `Approval pending: ${x.r.name || x.id}`, detail: x.days != null ? `submitted ${Math.floor(x.days)} d ago` : undefined, owner: 'Approvers',
        action: { label: 'Review the request', to: `/guard/approvals?id=${encodeURIComponent(x.id)}` } })
    }
    const rest = rows.slice(MAX_APPROVAL_ITEMS)
    if (rest.length) {
      add('pending-approvals', ['more', sc], 'Approvals', { severity: rest.some(x => sev(x) === 'high') ? 'high' : 'medium', evidence: `${rest.length}:${hashIds(rest.map(x => x.id))}`,
        title: `and ${rest.length} more approval${rest.length === 1 ? '' : 's'} pending`, owner: 'Approvers', action: { label: 'Open pending approvals', to: '/guard/approvals' } })
    }
  }

  const blocks = num(guardSummary && guardSummary.blocks), warns = num(guardSummary && guardSummary.warnings)
  if (blocks > 0) {
    // A block means enforcement worked: informational.
    add('guard-blocks', [sc, week], 'Guard', { severity: 'low', evidence: `blocks=2^${bucket(blocks)}`, title: `${blocks} request${blocks === 1 ? '' : 's'} blocked by Guard this week (rules working)`, owner: 'Guard rules', action: { label: 'Review in Safety', to: '/guard' } })
  } else if (warns > 0) {
    add('guard-warns', [sc, week], 'Guard', { severity: 'medium', evidence: `warns=2^${bucket(warns)}`, title: `${warns} Guard warning${warns === 1 ? '' : 's'} this week`, owner: 'Guard rules', action: { label: 'Review in Safety', to: '/guard' } })
  }

  const alertRows = Array.isArray(alerts) ? alerts : []
  if (alertRows.length > 0) {
    const n = alertRows.length
    add('quality-drift', [sc], 'Quality', { severity: 'high', evidence: `${n}:${hashIds(alertRows.map(a => (a && (a.id || a.alert_id || a.created_at)) || ''))}`,
      title: `${n} quality drift alert${n === 1 ? '' : 's'}`, detail: 'estimate', owner: 'Agent owner', action: { label: 'Open Quality', to: '/quality' } })
  }
  if (num(cache.misses) > 0) {
    add('cache-misses', [sc, win], 'Cache', { severity: num(cache.miss_cost_usd) >= 1 ? 'medium' : 'low', evidence: `bucket=${Math.floor(Math.log2(num(cache.misses)))}`,
      title: `${num(cache.misses)} cache miss${num(cache.misses) === 1 ? '' : 'es'}`, detail: `$${num(cache.miss_cost_usd).toFixed(2)} in this window`, owner: 'Run owner', action: { label: 'See runs by cache misses', to: '/runs?sort=cost' } })
  }
  if (num(ev.calls) > 0 && ev.coverage_pct !== undefined && num(ev.coverage_pct) < 50) {
    add('low-coverage', [sc, win], 'Evaluation', { severity: 'low', evidence: `band=${Math.floor(num(ev.coverage_pct) / 10)}`, title: `Only ${Math.round(num(ev.coverage_pct))}% of LLM calls are scored`, detail: 'estimate', owner: 'Evaluation owner', action: { label: 'Open Quality', to: '/quality' } })
  }
  if (num(safety.errors) > 0) {
    add('pipeline-errors', [sc, win], 'Pipeline', { severity: 'medium', evidence: `errors=2^${bucket(num(safety.errors))}`, title: `${num(safety.errors)} pipeline error${num(safety.errors) === 1 ? '' : 's'}`, owner: 'Platform', action: { label: 'Open Runs', to: '/runs' } })
  }
  return items
}

/** The reads behind the list, as [{name, state}] for the empty-state rule. state: a ds/status.js name, or 'loading' for a
    read that has not answered yet. `failed`: {alerts, held} true when the latest read of that signal failed;
    `guardError`: the latest guard-summary error text. */
export function attentionSources({ data, dataError, approvals, guardSummary, guardError, alerts, held, stuck, failed = {} } = {}) {
  const list = (v, bad) => (Array.isArray(v) ? (bad ? 'Stale' : 'Measured') : bad ? 'Unavailable' : 'loading')
  let appr = 'loading'
  if (approvals && approvals.denied) appr = 'Not permitted'
  else if (approvals && approvals.error) appr = 'Unavailable'
  else if (approvals && approvals.backend && approvals.backend.connected === false) appr = 'Unavailable'
  else if (approvals) appr = 'Measured'
  return [
    { name: 'overview', state: data ? 'Measured' : dataError ? 'Unavailable' : 'loading' },
    { name: 'approvals', state: appr },
    { name: 'guard', state: guardSummary ? (guardError ? 'Stale' : 'Measured') : guardError ? 'Unavailable' : 'loading' },
    { name: 'quality alerts', state: list(alerts, failed.alerts) },
    { name: 'held requests', state: list(held, failed.held) },
    // stuck alerts (GET /api/alerts/stuck): an old core (available:false) or a failed read is never an all clear
    { name: 'stuck alerts', state: stuck == null ? list(undefined, failed.stuck) : stuck.available === false ? 'Unavailable' : list(Array.isArray(stuck.alerts) ? stuck.alerts : null, failed.stuck || !Array.isArray(stuck.alerts)) },
  ]
}
