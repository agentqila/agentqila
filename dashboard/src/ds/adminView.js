// Pure helpers for the Admin Namespaces, Grants and Budgets screens. They only reshape what the API returned;
// every access decision (the effective privilege and its source) is Rust's.

// The run ids in a pasted block (one per line, or separated by commas or spaces), in order, without repeats.
export function parseRunIds(text) {
  const all = String(text || '').split(/[\s,]+/).filter(Boolean)
  const ids = [...new Set(all)]
  return { ids, found: all.length, duplicates: all.length - ids.length }
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
export function isUuid(id) { return UUID.test(String(id || '')) }

// "12 IDs found" with how many are not in UUID format and how many were repeated. Format only: whether a run exists
// is not known to the page.
export function runIdsLine(text) {
  const { ids, duplicates } = parseRunIds(text)
  if (ids.length === 0) return ''
  const bad = ids.filter(i => !isUuid(i)).length
  const parts = [`${ids.length} ${ids.length === 1 ? 'ID' : 'IDs'} found`]
  if (bad) parts.push(`${ids.length - bad} valid format · ${bad} not a UUID`)
  if (duplicates) parts.push(`${duplicates} repeated`)
  return parts.join(' · ')
}

// Existence of the pasted runs: `known` maps id -> true (found) | false (not found); an id not yet looked up is pending.
export const MAX_RUN_LOOKUPS = 50
export function foundLine(ids, known) {
  const list = (ids || []).filter(isUuid).slice(0, MAX_RUN_LOOKUPS)
  if (!list.length) return ''
  const k = known || {}
  const found = list.filter(i => k[i] === true).length
  const missing = list.filter(i => k[i] === false).length
  const pending = list.length - found - missing
  const over = (ids || []).filter(isUuid).length > MAX_RUN_LOOKUPS ? ` (first ${MAX_RUN_LOOKUPS} checked)` : ''
  return `${found} found · ${missing} not found${pending ? ` · ${pending} checking` : ''}${over}`
}

export function runsLabel(n) {
  return Number.isFinite(n) ? `${n} ${n === 1 ? 'run' : 'runs'}` : ''
}

// One sentence for the effective-permission answer ({privilege, source, capped}) the server returned.
export function describeEffective(eff, nameOf = id => id) {
  if (!eff) return 'No access: no grant on this node or above it.'
  const p = eff.privilege || 'none'
  const s = eff.source || {}
  let why
  if (s.kind === 'local_mode') why = 'because local mode gives one person every scope'
  else if (s.kind === 'role_admin') why = 'because the admin role covers the whole organization'
  else if (s.kind === 'grant' && s.on) why = `from the ${s.granted || p} grant on ${nameOf(s.on)}`
  else why = ''
  if (p === 'none') return 'No access: no grant on this node or above it.'
  const capped = eff.capped ? ' The role caps it below the grant.' : ''
  return `Can ${p}${why ? ` ${why}` : ''}.${capped}`
}

// The Budgets row: what is saved, this month's spend, and the usage bar. `summary` is a namespace summary
// ({month_usd, budget_usd}) or undefined while it loads or when it is not readable.
export function budgetRow(summary) {
  const budget = summary && Number.isFinite(summary.budget_usd) ? summary.budget_usd : null
  const spend = summary && Number.isFinite(summary.month_usd) ? summary.month_usd : null
  const pct = budget && budget > 0 && spend !== null ? Math.min(100, Math.round((spend / budget) * 100)) : null
  const over = budget !== null && spend !== null && budget > 0 && spend > budget
  return { budget, spend, pct, over, source: budget !== null ? 'Set here' : 'Not set' }
}

// The caption under a budget's usage: "60% of $5,000", or "No budget set" (uses budgetRow's answer).
export function budgetCaption(row) {
  if (row.budget === null) return 'No budget set'
  return row.pct === null ? `Budget ${usd(row.budget)}` : `${row.pct}% of ${usd(row.budget)}`
}

export const BUDGET_NOTE = 'Source says where a budget comes from: "Set here" is saved on the namespace; "Not set" has no budget and nothing is inherited.'

// The small chip beside a catalog or namespace: Default (the built-in one) or Mirror (owned by a connector).
export function nodeBadge(node, mirror) {
  if (mirror) return 'Mirror'
  return node && (node.id === 'cat_default' || node.id === 'ns_default') ? 'Default' : ''
}

export function usd(n) {
  return Number.isFinite(n) ? `$${n.toFixed(2)}` : '—'
}
