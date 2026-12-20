// Account › Cost and the workspace Budget tile (slice 4 spec 7.3-7.4): money, budget badges, reason and enforcement
// lines, the overshoot bound, window labels, and the cost table rows. Pure: every number comes from the server
// (cc_llm_usage priced by cc_rules::spend, budget status and forecast from budget.rs); nothing here decides a budget.

const MICROS = 1_000_000

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

function num(v) {
  if (typeof v === 'number') return Number.isFinite(v) ? v : null
  if (typeof v === 'bigint') {
    const n = Number(v)
    return Number.isFinite(n) ? n : null
  }
  if (typeof v === 'string' && v.trim() !== '') {
    const n = Number(v)
    return Number.isFinite(n) ? n : null
  }
  return null
}

function fixed(n, digits) {
  return n.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}

// USD from a server value: a number or decimal string is dollars; {micros} or a bigint is micro-dollars, as is any
// value when unit is 'micros'. null when unreadable.
export function toUsd(value, unit = 'usd') {
  if (value && typeof value === 'object') {
    // One level only: {micros: {micros: ...}} (or a cycle) is unreadable, never a recursion.
    const inner = 'micros' in value ? value.micros : ('usd' in value ? value.usd : null)
    if (inner && typeof inner === 'object') return null
    if ('micros' in value) return toUsd(inner, 'micros')
    return inner === null ? null : toUsd(inner)
  }
  if (typeof value === 'bigint') {
    // Whole dollars and the micro remainder apart, so a total past 2^53 micros keeps its cents.
    const m = BigInt(MICROS)
    const usd = Number(value / m) + Number(value % m) / MICROS
    return Number.isFinite(usd) ? usd : null
  }
  const n = num(value)
  if (n === null) return null
  const usd = unit === 'micros' ? n / MICROS : n
  return Number.isFinite(usd) ? usd : null
}

// "$1,550.00"; 4 decimals below $1 ("$0.0420"), "$0.00" for zero, "< $0.0001" for a crumb, "—" when unreadable.
export function money(value, unit = 'usd') {
  const usd = toUsd(value, unit)
  if (usd === null) return '—'
  if (usd === 0) return '$0.00'
  const sign = usd < 0 ? '-' : ''
  const a = Math.abs(usd)
  if (a < 0.00005) return usd < 0 ? '> -$0.0001' : '< $0.0001'
  const digits = Math.round(a * 100) / 100 >= 1 ? 2 : 4
  return `${sign}$${fixed(a, digits)}`
}

// Badge statuses (tones in badges.js): ok | warning | exceeded | blocked | unknown | none. A reason this page does
// not know reads as unknown, never as ok.
const BADGES = {
  within: ['ok', 'ok'],
  budget_warning: ['warning', 'warning'],
  budget_exceeded: ['exceeded', 'exceeded'],
  budget_exhausted: ['blocked', 'blocked'],
  department_budget_exceeded: ['exceeded', 'exceeded'],
  budget_unknown: ['unknown', 'unknown'],
  budget_unavailable: ['unknown', 'unknown'],
}

// The used share of the limit for a % bar, clamped to 0..100; null without a limit.
export function usedPct(status) {
  if (!status) return null
  const pct = num(status.pct)
  if (pct !== null) return Math.max(0, Math.min(100, pct))
  const spent = toUsd(status.spent_micros, 'micros')
  const limit = toUsd(status.limit_micros, 'micros')
  if (spent === null || !limit) return null
  return Math.max(0, Math.min(100, (spent / limit) * 100))
}

// {status, label, pct} for a StatusBadge and its % bar, from a budget status (budget_status_of: {action, reason,
// pct, spent_micros, limit_micros, ...}); no status or no_budget is {status: 'none', label: 'no budget', pct: null}.
export function budgetBadge(status) {
  if (!status || typeof status !== 'object' || status.reason === 'no_budget') {
    return { status: 'none', label: 'no budget', pct: null }
  }
  const pair = status.action === 'block' && status.reason !== 'budget_unavailable'
    ? BADGES.budget_exhausted
    : (Object.hasOwn(BADGES, status.reason) ? BADGES[status.reason] : BADGES.budget_unknown)
  return { status: pair[0], label: pair[1], pct: usedPct(status) }
}

const REASONS = {
  no_budget: 'No budget set for this workspace.',
  within: 'Within budget.',
  budget_warning: 'Past the warning threshold; requests continue.',
  budget_exceeded: 'Budget exceeded; requests continue (warn only).',
  budget_exhausted: 'Budget exhausted; requests are refused until the period resets.',
  department_budget_exceeded: 'The department budget is used up; requests follow the department action (refused, or warn only).',
  budget_unknown: 'Spend counters are out of date; requests continue (cost rules fail open).',
  budget_unavailable: 'Spend counters are out of date; requests are refused (cost rules fail closed).',
  workspace_archived: 'The workspace is archived; it keeps its history but cannot get a new budget.',
  exceeds_department_headroom: 'That limit is more than the department budget has left to give. Ask an organization admin, or lower it.',
  department_not_found: 'That department no longer exists.',
  department_archived: 'The department is archived; it cannot get a new budget.',
}

// A sentence for a budget reason code (or an API error code); an unknown code is shown as it is.
export function reasonText(code) {
  if (typeof code !== 'string' || !code) return '—'
  return Object.hasOwn(REASONS, code) ? REASONS[code] : code
}

// The consequence of an enforcement choice, in one line (the Set budget dialog).
export function enforceLine(enforce, warnPct = 80) {
  const w = Number.isInteger(warnPct) && warnPct >= 1 && warnPct <= 100 ? warnPct : 80
  const warn = w < 100 ? `Warns at ${w}% of the limit` : 'No warning before the limit'
  if (enforce === 'block') {
    return `${warn}; at the limit every request is refused (400 budget_exhausted) until the period resets.`
  }
  return `${warn} and again at the limit; requests are never refused.`
}

// The overshoot bound of a blocking budget (spec 6.5), stated next to every blocking budget.
export function boundLine() {
  return 'A blocking budget can be overshot by the cost of requests already in flight plus the other proxy replicas\' '
    + 'traffic since their last flush: about 2 s of it on a fast database, and more for a replica whose flushes keep '
    + 'failing.'
}

export const COST_WINDOWS = ['period', '7d', '30d', '90d']

function toDate(now) {
  if (now instanceof Date) return now
  if (typeof now === 'number') return new Date(now < 1e12 ? now * 1000 : now)
  if (typeof now === 'string') return new Date(now)
  return new Date()
}

// "This month (Oct 2026)" (the UTC calendar month), "Last 7 days", ...; an unknown window reads as the period.
export function windowLabel(window, now = Date.now()) {
  if (window === '7d') return 'Last 7 days'
  if (window === '30d') return 'Last 30 days'
  if (window === '90d') return 'Last 90 days'
  const d = toDate(now)
  if (Number.isNaN(d.getTime())) return 'This month'
  return `This month (${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()})`
}

// "resets 1 Nov" from a status's resets_at_s (epoch seconds, UTC); '' when unreadable.
export function resetsText(resetsAtS) {
  const s = num(resetsAtS)
  if (s === null) return ''
  const d = new Date(s * 1000)
  if (Number.isNaN(d.getTime())) return ''
  return `resets ${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]}`
}

// True when budget.rs' status refuses the workspace for the rest of the period (budget_exhausted): it spends no more
// this period, so pages show no forecast for it ("—", spec 7.3 wireframe). Fail-closed refusals keep theirs.
export function exhausted(status) {
  return !!status && typeof status === 'object' && status.action === 'block' && status.reason === 'budget_exhausted'
}

// A dollar figure of a server object: its integer `<key>_micros` when present (exact), else its `<key>_usd`.
function usdField(o, key) {
  if (!o) return null
  const usd = toUsd(o[`${key}_micros`], 'micros')
  return usd !== null ? usd : toUsd(o[`${key}_usd`])
}

function count(v) {
  const n = num(v)
  return n === null ? 0 : n
}

// The rows of the Account › Cost table from GET /api/account/cost: one per workspace, sorted by spend (highest
// first, then name), then the unattributed row last when the response has one. Each row: {id, name, archived,
// unattributed, spendUsd, limitUsd, enforce, badge, forecastUsd, cacheUsd, compressionUsd, requests, unpriced,
// warned, blocked}.
export function costRows(api) {
  const list = api && Array.isArray(api.workspaces) ? api.workspaces : []
  const rows = list.filter(w => w && typeof w === 'object').map((w) => {
    const budget = w.budget && typeof w.budget === 'object' ? w.budget : null
    const raw = budget && budget.status !== undefined ? budget.status : w.budget_status
    const status = raw && typeof raw === 'object' ? raw : null
    // A limit of 0 (budget_status_of without a budget) or a no_budget status is no budget, not a $0.00 one.
    const rawLimit = usdField(budget, 'limit') ?? usdField(status, 'limit')
    const limit = rawLimit !== null && rawLimit > 0 && !(status && status.reason === 'no_budget') ? rawLimit : null
    const id = typeof w.workspace_id === 'string' ? w.workspace_id : (typeof w.id === 'string' ? w.id : '')
    return {
      id,
      name: typeof w.name === 'string' && w.name ? w.name : id,
      archived: w.archived === true || w.status === 'archived',
      unattributed: false,
      spendUsd: usdField(w, 'spend') ?? 0,
      limitUsd: limit,
      enforce: (budget && budget.enforce) || (status && status.enforce) || null,
      badge: budgetBadge(limit === null ? null : status || { reason: 'budget_unknown' }),
      forecastUsd: exhausted(status) ? null : (usdField(w, 'forecast') ?? usdField(status, 'forecast')),
      cacheUsd: usdField(w, 'cache_savings') ?? 0,
      compressionUsd: usdField(w, 'compression_savings') ?? 0,
      requests: count(w.requests),
      unpriced: count(w.unpriced_requests),
      warned: count(w.warned),
      blocked: count(w.blocked),
    }
  })
  rows.sort((a, b) => (b.spendUsd - a.spendUsd) || a.name.localeCompare(b.name))
  const u = api && api.unattributed && typeof api.unattributed === 'object' ? api.unattributed : null
  if (u) {
    rows.push({
      id: '', name: 'Unattributed', archived: false, unattributed: true,
      spendUsd: usdField(u, 'spend') ?? 0, limitUsd: null, enforce: null, badge: null, forecastUsd: null,
      cacheUsd: usdField(u, 'cache_savings') ?? 0, compressionUsd: usdField(u, 'compression_savings') ?? 0,
      requests: count(u.requests), unpriced: count(u.unpriced_requests), warned: 0, blocked: 0,
    })
  }
  return rows
}

// Sums of costRows: total spend (every row, unattributed included), the sum of budget limits, and the two savings,
// kept separate (spec 7.2: never one claim). The org forecast is the server's (totals.forecast_micros), not a sum here.
// Sums are taken in integer micro-dollars, so a total is exact (0.1 + 0.2 is $0.30, not 0.30000000000000004).
export function costTotals(rows) {
  const keys = { spendUsd: 'spendUsd', budgetUsd: 'limitUsd', cacheUsd: 'cacheUsd', compressionUsd: 'compressionUsd' }
  const m = { spendUsd: 0, budgetUsd: 0, cacheUsd: 0, compressionUsd: 0 }
  let requests = 0
  for (const r of Array.isArray(rows) ? rows : []) {
    if (!r || typeof r !== 'object') continue
    for (const [out, field] of Object.entries(keys)) m[out] += toMicros(r[field] || 0)
    requests += r.requests || 0
  }
  const t = {}
  for (const out of Object.keys(keys)) t[out] = m[out] / MICROS
  t.requests = requests
  return t
}

// Integer micro-dollars of a server dollar figure (number, decimal string or {micros}); 0 when unreadable. For chart
// heights only: every figure shown as text goes through money().
export function toMicros(value, unit = 'usd') {
  const usd = toUsd(value, unit)
  return usd === null ? 0 : Math.round(usd * MICROS)
}

// The daily stacked bars of Account › Cost from GET /api/account/cost: {keys: [{id, name}], rows: [{day, <id>:
// micros}]} with one key per workspace that spent in the window (unattributed as id '' -> 'unattributed'), days
// ascending, a missing day of a workspace being 0.
export function dailySeries(api) {
  const list = api && Array.isArray(api.workspaces) ? api.workspaces.filter(w => w && typeof w === 'object') : []
  const sources = list.map(w => ({ id: String(w.workspace_id ?? w.id ?? ''), name: w.name || w.workspace_id || w.id,
    daily: w.daily }))
  if (api && api.unattributed && typeof api.unattributed === 'object') {
    sources.push({ id: 'unattributed', name: 'Unattributed', daily: api.unattributed.daily })
  }
  const byDay = new Map()
  const keys = []
  for (const s of sources) {
    const days = Array.isArray(s.daily) ? s.daily : []
    let spent = false
    for (const d of days) {
      if (!d || typeof d.day !== 'string') continue
      const m = d.spend_micros !== undefined ? toMicros(d.spend_micros, 'micros') : toMicros(d.spend_usd)
      if (!m) continue
      spent = true
      if (!byDay.has(d.day)) byDay.set(d.day, { day: d.day })
      const row = byDay.get(d.day)
      row[s.id] = (row[s.id] || 0) + m
    }
    if (spent) keys.push({ id: s.id, name: s.name })
  }
  const rows = [...byDay.values()].sort((a, b) => (a.day < b.day ? -1 : a.day > b.day ? 1 : 0))
  for (const r of rows) for (const k of keys) if (!(k.id in r)) r[k.id] = 0
  return { keys, rows }
}

// The consequence of the org's cost rules fail mode (Account › Cost › Settings), in one line.
export function failLine(mode) {
  const sticky = ' A workspace already seen at its blocking limit this period is refused in either mode.'
  if (mode === 'closed') {
    return 'When spend counters are out of date or the budget engine fails, requests to workspaces with a budget are '
      + 'answered 503 (fail closed).' + sticky
  }
  return 'When spend counters are out of date or the budget engine fails, requests are forwarded and recorded '
    + '(fail open).' + sticky
}

// {status, label} for the ledger vs usage reconciliation of a workspace's period (spec 7.2): a warning above a 1%
// difference, or when the ledger holds spend that usage does not (diff_pct null); null without a reconciliation.
export function reconciliationBadge(rec) {
  if (!rec || typeof rec !== 'object') return null
  const diff = num(rec.diff_pct)
  if (diff === null) {
    const ledger = num(rec.ledger_micros)
    return ledger ? { status: 'warning', label: 'ledger only' } : { status: 'ok', label: 'matches' }
  }
  if (Math.abs(diff) > 1) return { status: 'warning', label: `${diff > 0 ? '+' : ''}${fixed(diff, 1)}%` }
  return { status: 'ok', label: 'matches' }
}
