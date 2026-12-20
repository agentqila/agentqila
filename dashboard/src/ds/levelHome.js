// Level home (organization, catalog, schema): the figures, reading guides and Needs-attention items, built ONLY from
// what the node answers carry: /api/catalog/nodes/{id} (summary, child_summaries), /api/catalog/nodes/{id}/home
// (spend_daily, budgets) and, for a manager, the node's grants. Pure. A missing figure is null / 'needs data', never 0.
const fin = x => typeof x === 'number' && Number.isFinite(x)
const usd = v => `$${Number(v).toFixed(2)}`
export const UNASSIGNED = 'ns_unassigned'
export const NEAR_BUDGET_PCT = 80

/** Daily spend answer -> plain number series (oldest first); [] when absent. */
export function dailySeries(rows) {
  return (Array.isArray(rows) ? rows : []).map(r => (r && fin(r.usd) ? r.usd : null)).filter(x => x !== null)
}

/** Spend against a monthly budget. status: 'none' (no budget) | 'ok' | 'near' | 'over'. pct is rounded, null without a budget. */
export function budgetState(spent, budget) {
  if (!fin(budget) || budget <= 0) return { status: 'none', pct: null }
  if (!fin(spent)) return { status: 'none', pct: null }
  const pct = Math.round(spent / budget * 100)
  return { status: pct >= 100 ? 'over' : pct >= NEAR_BUDGET_PCT ? 'near' : 'ok', pct }
}
export const BUDGET_WORD = { none: 'No budget', ok: 'Within budget', near: 'Near budget', over: 'Over budget' }

/** The children of a node as comparable rows, biggest spend first. children: the tree nodes below; sums: child_summaries
    ({id: {assets, runs, month_usd}}); budgets: {id: monthly_usd}. share is of the listed spend (null when none was spent). */
export function compareChildren(children, sums, budgets) {
  const rows = (Array.isArray(children) ? children : []).filter(Boolean).map(c => {
    const s = (sums && sums[c.id]) || null
    const budget = budgets && fin(budgets[c.id]) ? budgets[c.id] : null
    const month = s && fin(s.month_usd) ? s.month_usd : null
    return { id: c.id, name: c.name, kind: c.kind, assets: s && fin(s.assets) ? s.assets : null, runs: s && fin(s.runs) ? s.runs : null,
      month_usd: month, budget_usd: budget, budget: budgetState(month, budget), unassigned: c.id === UNASSIGNED }
  })
  const total = rows.reduce((a, r) => a + (r.month_usd || 0), 0)
  rows.forEach(r => { r.share = total > 0 && r.month_usd !== null ? Math.round(r.month_usd / total * 100) : null })
  return rows.sort((a, b) => (b.month_usd || 0) - (a.month_usd || 0) || String(a.name).localeCompare(String(b.name)))
}

/** Runs assigned to a schema vs not: from the compared rows (the unassigned bucket is its own schema). */
export function runSplit(rows) {
  const list = Array.isArray(rows) ? rows : []
  const un = list.find(r => r.unassigned)
  if (!un || un.runs === null) return null
  const assigned = list.filter(r => !r.unassigned).reduce((a, r) => a + (r.runs || 0), 0)
  return { assigned, unassigned: un.runs, unassigned_usd: un.month_usd }
}

/** Grants on a node (catalogApi.grants rows) as a summary; null when the viewer may not list them. */
export function grantsSummary(grants) {
  if (!Array.isArray(grants)) return null
  const direct = grants.filter(g => g && !g.inherited)
  const principals = new Set(grants.filter(Boolean).map(g => g.principal))
  const by = {}
  direct.forEach(g => { by[g.privilege] = (by[g.privilege] || 0) + 1 })
  return { total: grants.length, direct: direct.length, inherited: grants.length - direct.length, principals: principals.size, by }
}
export function grantsText(s) {
  if (!s) return ''
  const parts = Object.entries(s.by).sort().map(([p, n]) => `${n} ${p}`)
  return `${s.principals} ${s.principals === 1 ? 'principal' : 'principals'} · ${s.direct} direct${s.inherited ? `, ${s.inherited} inherited` : ''}${parts.length ? ` (${parts.join(', ')})` : ''}`
}

/** Needs-attention items for a level. in: {kind, node:{id,name}, summary (namespace), rows (compareChildren of the level's
    children), schemaRows (compareChildren of the schemas below, for budgets and the run split), split (runSplit),
    grants (grantsSummary|null), canManage, paths:{permissions, assets, budgets, assign, child(id)}}. Each item has one action. */
export function levelAttention({ kind, node, summary, rows, schemaRows, split, grants, canManage, paths } = {}) {
  const items = []
  const p = paths || {}
  const list = Array.isArray(rows) ? rows : []
  const schemas = Array.isArray(schemaRows) ? schemaRows : list
  const budgetsTo = p.budgets || '/admin/budgets'
  const assignTo = p.assign || '/admin/namespaces'
  const child = id => (p.child ? p.child(id) : '')
  const name = node && node.name ? node.name : 'this level'
  if (kind === 'namespace') {
    const s = summary || {}
    const b = budgetState(s.month_usd, s.budget_usd)
    if (b.status === 'over') items.push({ id: `over-${node.id}`, severity: 'high', title: `${name} is over its monthly budget`, detail: `${usd(s.month_usd)} of ${usd(s.budget_usd)}`, owner: 'Schema owner', action: { label: 'Review budget', to: budgetsTo } })
    else if (b.status === 'near') items.push({ id: `near-${node.id}`, severity: 'medium', title: `${name} used ${b.pct}% of its monthly budget`, detail: `${usd(s.month_usd)} of ${usd(s.budget_usd)}`, owner: 'Schema owner', action: { label: 'Review budget', to: budgetsTo } })
    else if (b.status === 'none' && fin(s.month_usd) && s.month_usd > 0 && !(node && node.id === UNASSIGNED)) items.push({ id: `nobudget-${node.id}`, severity: 'low', title: `${name} has spend (${usd(s.month_usd)}) but no budget`, owner: 'Schema owner', action: { label: 'Set a budget', to: budgetsTo } })
    if (node && node.id === UNASSIGNED && fin(s.runs) && s.runs > 0) items.push({ id: 'unassigned-runs', severity: 'medium', title: `${s.runs} run${s.runs === 1 ? ' has' : 's have'} no schema`, owner: 'Admin', action: { label: 'Assign runs', to: assignTo } })
    const assets = s.assets && typeof s.assets === 'object' ? Object.values(s.assets).reduce((a, n) => a + (fin(n) ? n : 0), 0) : null
    if (assets === 0 && node && node.id !== UNASSIGNED && p.assets) items.push({ id: `empty-${node.id}`, severity: 'low', title: `${name} has no registered assets`, owner: 'Schema owner', action: { label: 'Open assets', to: p.assets } })
  } else {
    schemas.forEach(r => {
      if (r.unassigned) return
      if (r.budget.status === 'over') items.push({ id: `over-${r.id}`, severity: 'high', title: `${r.name} is over its monthly budget`, detail: `${usd(r.month_usd)} of ${usd(r.budget_usd)}`, owner: 'Schema owner', action: { label: `Open ${r.name}`, to: child(r.id) } })
      else if (r.budget.status === 'near') items.push({ id: `near-${r.id}`, severity: 'medium', title: `${r.name} used ${r.budget.pct}% of its monthly budget`, detail: `${usd(r.month_usd)} of ${usd(r.budget_usd)}`, owner: 'Schema owner', action: { label: `Open ${r.name}`, to: child(r.id) } })
    })
    const spending = list.filter(r => !r.unassigned && (r.month_usd || 0) > 0)
    if (spending.length > 1 && spending[0].share !== null && spending[0].share >= 60) {
      items.push({ id: `concentrated-${spending[0].id}`, severity: 'low', title: `${spending[0].name} is ${spending[0].share}% of spend here`, owner: 'Owner', action: { label: `Open ${spending[0].name}`, to: child(spending[0].id) } })
    }
    if (split && split.unassigned > 0) {
      items.push({ id: 'unassigned-runs', severity: 'medium', title: `${split.unassigned} run${split.unassigned === 1 ? ' has' : 's have'} no schema`, detail: fin(split.unassigned_usd) && split.unassigned_usd > 0 ? `${usd(split.unassigned_usd)} this month` : undefined, owner: 'Admin', action: { label: 'Assign runs', to: assignTo } })
    }
    const noBudget = schemas.filter(r => !r.unassigned && r.budget.status === 'none' && (r.month_usd || 0) > 0)
    if (noBudget.length) items.push({ id: 'no-budget', severity: 'low', title: `${noBudget.length} schema${noBudget.length === 1 ? '' : 's'} with spend and no budget`, detail: noBudget.slice(0, 3).map(r => r.name).join(', '), owner: 'Admin', action: { label: 'Set budgets', to: budgetsTo } })
  }
  if (canManage && grants && grants.total === 0) {
    items.push({ id: 'no-grants', severity: 'medium', title: `No one has access to ${name}`, owner: 'Admin', action: { label: 'Open permissions', to: p.permissions || budgetsTo } })
  }
  return items
}

/** An attention item or guide whose action points into /admin is disabled for a non-admin, with the reason. */
export function gateAdmin(items, isAdmin) {
  return (Array.isArray(items) ? items : []).map(i => (i.action && String(i.action.to).startsWith('/admin') && !isAdmin ? { ...i, allowed: false, denyReason: 'Ask an org admin' } : i))
}

const runsUrl = ids => `/runs?window=7d&ids=${ids.slice(0, 50).join(',')}`
const isId = x => typeof x === 'string' && /^[0-9a-fA-F-]{36}$/.test(x)

/** The guard's 7-day figures of a level (the `guard` of GET /api/catalog/nodes/{id}/home) -> null when not served, else
    {warnings, blocks, runs, url, rules:[{kind, action, severity, count, runs, url}]}. Every url opens the Runs list on the
    run ids behind the count (the first 50). Nothing is counted here; the counts are the server's. */
export function guardView(g) {
  if (!g || typeof g !== 'object' || !fin(g.warnings) || !fin(g.blocks) || !Array.isArray(g.by_rule)) return null
  const ids = a => (Array.isArray(a) ? a.filter(isId) : [])
  return { warnings: g.warnings, blocks: g.blocks, runs: fin(g.runs) ? g.runs : 0, url: ids(g.run_ids).length ? runsUrl(ids(g.run_ids)) : null,
    rules: g.by_rule.filter(r => r && fin(r.count)).map(r => ({ kind: String(r.kind), action: r.action, severity: r.action === 'block' ? 'Block' : 'Warning',
      count: r.count, runs: fin(r.runs) ? r.runs : 0, url: ids(r.run_ids).length ? runsUrl(ids(r.run_ids)) : null })) }
}
