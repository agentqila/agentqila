// Pure helpers for the level-home sections the wireframe adds (banner line, cost forecast, budget-against-spend panel,
// grants by level, SLO/forecast/access tiles). Built only from what the node answers carry; a missing figure is null,
// never a guess. Complements ds/levelHome.js.
const fin = x => typeof x === 'number' && Number.isFinite(x)
const usd0 = v => `$${Math.round(Number(v)).toLocaleString('en-US')}`

/** Day of month and days in the month of `now` (UTC, the same clock the month spend uses). */
export function monthClock(now = new Date()) {
  const y = now.getUTCFullYear(), m = now.getUTCMonth()
  return { day: now.getUTCDate(), days: new Date(Date.UTC(y, m + 1, 0)).getUTCDate() }
}

/** Straight-line month-end forecast from the month so far: spent / day * days. null without spend or before day 1 ended
    (day 1 is too little to extrapolate: the forecast needs at least 2 days). budget may be null. */
export function forecastMonth(spent, budget, now = new Date()) {
  const { day, days } = monthClock(now)
  if (!fin(spent) || day < 2) return null
  const forecast = spent / day * days
  const hasBudget = fin(budget) && budget > 0
  const pct = hasBudget ? Math.round(forecast / budget * 100) : null
  const overBy = hasBudget && forecast > budget ? { usd: forecast - budget, pct: Math.round((forecast - budget) / budget * 100) } : null
  const daysToLimit = hasBudget && spent < budget && forecast > budget ? Math.ceil((budget - spent) / (spent / day)) : null
  return { forecast, day, days, budget: hasBudget ? budget : null, pct, overBy, daysToLimit }
}

/** Cost-forecast tile: {value, state, sub, pct, tone, noData}. noData names the register id when there is no budget or no spend to
    work from. state is a word: 'On track' | 'At risk' | 'Over by N%'. */
export function forecastTile(spent, budget, now) {
  const f = forecastMonth(spent, budget, now)
  if (!f) return { noData: 'mini.forecast', value: '', state: '', sub: '', pct: 0, tone: 'none' }
  if (f.budget === null) return { noData: 'mini.forecast', value: `${usd0(f.forecast)} forecast`, state: '', sub: 'no budget to compare with', pct: 0, tone: 'none' }
  const over = f.pct > 100, near = f.pct >= 85
  return { noData: null, value: `${usd0(f.forecast)} of ${usd0(f.budget)}`, state: over ? `Over by ${f.overBy.pct}%` : near ? 'At risk' : 'On track', sub: 'at month end', pct: Math.min(100, f.pct), tone: over ? 'bad' : near ? 'warn' : 'ok' }
}

/** Sentence segments of the banner under the title: [{text, strong}]. kind: org | catalog | namespace. */
export function bannerSegments({ spent, budget, forecast, warnings, blocks, quality } = {}) {
  const seg = []
  const b = (text, strong = false) => seg.push({ text, strong })
  if (fin(spent) && fin(budget) && budget > 0) { b(usd0(spent), true); b(` of ${usd0(budget)} this month. `) }
  else if (fin(spent)) { b(usd0(spent), true); b(' this month, no budget set. ') }
  else b('Spend this month: no data. ')
  if (forecast && forecast.budget !== null) {
    b(`Forecast ${usd0(forecast.forecast)}`, true)
    b(forecast.overBy ? `, over budget${forecast.daysToLimit ? ` in about ${forecast.daysToLimit} days` : ''}. ` : ', inside budget. ')
  }
  if (fin(warnings)) b(`${warnings} warnings, ${fin(blocks) ? (blocks === 0 ? 'none blocking' : `${blocks} blocking`) : 'blocking not recorded'}.`)
  if (fin(quality)) { b(' Quality score '); b(String(quality), true); b('.') }
  return seg
}

/** Grants of a level in the order of reach (browse, read, content, manage): [{level, count, who}] from
    catalogApi.grants rows ({principal, principal_kind, privilege}). null in -> null (not allowed to list). */
export function grantsByLevel(grants) {
  if (!Array.isArray(grants)) return null
  const order = ['manage', 'content', 'read', 'browse']
  return order.map(level => {
    const rows = grants.filter(g => g && g.privilege === level)
    const kinds = {}
    rows.forEach(g => { const k = g.principal_kind || 'principal'; kinds[k] = (kinds[k] || 0) + 1 })
    const who = Object.entries(kinds).sort().map(([k, n]) => `${n} ${k}${n === 1 ? '' : 's'}`).join(', ')
    return { level, count: rows.length, who: who || 'nobody' }
  })
}

/** Budget-against-spend rows of a level: spent so far, forecast, sum of the child budgets. Each {label, value, pct, tone, note}. */
export function budgetPanel({ spent, budget, forecast, childBudgetSum, now } = {}) {
  const { day, days } = monthClock(now || new Date())
  const rows = []
  const hasB = fin(budget) && budget > 0
  rows.push({ label: 'Spent so far', value: fin(spent) ? (hasB ? `${usd0(spent)} of ${usd0(budget)}` : usd0(spent)) : 'no data',
    pct: hasB && fin(spent) ? Math.min(100, Math.round(spent / budget * 100)) : null, tone: hasB && spent / budget >= 0.85 ? 'warn' : 'ok', note: `Day ${day} of ${days}` })
  rows.push(forecast ? { label: 'Forecast at month end', value: usd0(forecast.forecast), pct: forecast.pct === null ? null : Math.min(100, forecast.pct), tone: forecast.overBy ? 'bad' : 'ok',
    note: forecast.overBy ? `Over by ${usd0(forecast.overBy.usd)} (${forecast.overBy.pct}%)` : forecast.budget === null ? 'No budget to compare with' : 'Inside budget' }
    : { label: 'Forecast at month end', value: 'no data', pct: null, tone: 'ok', note: 'needs at least 2 days of spend' })
  if (fin(childBudgetSum) && childBudgetSum > 0) {
    const diff = hasB ? childBudgetSum - budget : null
    rows.push({ label: 'Child budgets added up', value: usd0(childBudgetSum), pct: hasB ? Math.min(100, Math.round(childBudgetSum / budget * 100)) : null, tone: diff !== null && diff > 0 ? 'warn' : 'ok',
      note: diff !== null && diff > 0 ? `Higher than this budget by ${usd0(diff)}. Worth a look.` : 'Within this budget' })
  }
  return rows
}

/** Short audit highlights from /api/audit rows: the most recent changes first, at most `n`. kind is a word. */
export function auditHighlights(rows, changeType, isChange, n = 5) {
  const KIND = { grant: 'Grant', budget: 'Budget', rule: 'Rule', policy: 'Policy', access: 'Access', other: 'Change' }
  return (Array.isArray(rows) ? rows : []).filter(r => r && isChange(r)).slice(0, n)
    .map(r => ({ id: r.id, when: r.timestamp, text: `${r.actor || 'someone'}: ${String(r.action || '').replace(/^[A-Z]+ /, '')}`, kind: KIND[changeType(r)] || 'Change' }))
}
