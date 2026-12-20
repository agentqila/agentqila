// Run heatmap extras (wireframe RunHeatmap): headline sentence, row totals, column heads, hover detail, legend and live holds.
// Pure; built from buildHeat() output (ds/runHeat.js). Nothing is estimated: a figure that is not recorded is left out.
import { HEAT_LEVELS } from './heat.js'
import { cellText } from './runHeat.js'

const METRIC_UNIT = { activity: 'requests', cost: 'cost', warnings: 'warnings', errors: 'errors' }
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`
const day = (ms, locale) => new Date(ms).toLocaleDateString(locale, { month: 'short', day: 'numeric' })
const hm = (ms, locale) => new Date(ms).toLocaleTimeString(locale, { hour: '2-digit', minute: '2-digit', hour12: false })

/** "81 h", "3 h 20 min", "12 min", "40 s" from a span in ms. */
export function spanText(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return '0 s'
  const s = Math.round(ms / 1000)
  if (s < 60) return `${s} s`
  const m = Math.round(s / 60)
  if (m < 60) return `${m} min`
  const h = Math.floor(m / 60), r = m % 60
  return h >= 10 || !r ? `${h} h` : `${h} h ${r} min`
}

/** Totals over every cell of the heat. -> {cost, warnings, errors, requests, agents, spanMs, busiest: {row, cell}|null} */
export function heatTotals(heat) {
  let cost = 0, warnings = 0, errors = 0, requests = 0
  let busiest = null
  const rows = heat && Array.isArray(heat.rows) ? heat.rows : []
  for (const r of rows) for (const c of r.cells) {
    cost += c.cost; warnings += c.warnings; errors += c.errors; requests += c.activity
    if (c.activity > 0 && (!busiest || c.activity > busiest.cell.activity)) busiest = { row: r, cell: c }
  }
  const b = heat && Array.isArray(heat.buckets) ? heat.buckets : []
  return { cost, warnings, errors, requests, agents: rows.filter((r) => r.cells.some((c) => c.activity > 0)).length,
    spanMs: b.length ? b[b.length - 1].end - b[0].start : 0, busiest }
}

/** Headline sentence from the real totals: "$278.91 over 81 h by 8 agents. 177 warnings, 4 errors, 4 requests held in debug
    mode. Busiest window: general-purpose 2, Oct 31, 08:00." `heldNow` is null when the live list is not readable (clause left out). */
export function heatHeadline(heat, { heldNow = null, locale = 'en-US' } = {}) {
  if (!heat || !heat.buckets || !heat.buckets.length) return 'No requests recorded for this run yet.'
  const t = heatTotals(heat)
  const money = `$${t.cost < 0.01 && t.cost > 0 ? t.cost.toFixed(4) : t.cost.toFixed(2)}`
  const parts = [`${money} over ${spanText(t.spanMs)} by ${plural(t.agents, 'agent')}.`]
  const tail = [plural(t.warnings, 'warning'), plural(t.errors, 'error')]
  if (heldNow !== null) tail.push(`${plural(heldNow, 'request')} held in debug mode`)
  parts.push(`${tail.join(', ')}.`)
  if (t.busiest) parts.push(`Busiest window: ${t.busiest.row.label.replace(' (live)', '')}, ${day(t.busiest.cell.start, locale)}, ${hm(t.busiest.cell.start, locale)}.`)
  return parts.join(' ')
}

/** Total shown at the end of a row for the metric. */
export function rowTotal(row, metric) {
  const v = row.cells.reduce((s, c) => s + c[metric], 0)
  return metric === 'cost' ? cellText('cost', { cost: v }) : String(v)
}

/** Column head: the time of day, with the date added at the first bucket and where the day changes (spans over a day). */
export function bucketHead(buckets, i, locale = 'en-US') {
  const b = buckets[i]
  const first = buckets[0]
  const spansDays = day(first.start, locale) !== day(buckets[buckets.length - 1].start, locale)
  const newDay = i === 0 || day(b.start, locale) !== day(buckets[i - 1].start, locale)
  return { time: hm(b.start, locale), date: spansDays && newDay ? day(b.start, locale) : '' }
}

/** Legend entries for the metric: level digit, word and, for the highest level, the real maximum. */
export function heatLegend(metric, heat) {
  const max = heat && heat.max ? heat.max[metric] || 0 : 0
  return HEAT_LEVELS.map((l) => ({ n: l.level, label: l.label, bg: l.bg, fg: l.fg,
    text: l.level === 0 ? 'none' : l.level === 4 && max > 0 ? `${l.label} (${cellText(metric, { [metric]: max, cost: max })})` : l.label }))
}
export const legendTitle = (metric) => `Level, by ${METRIC_UNIT[metric] || metric}`

/** Hover / pinned detail of a cell: {head, body}. */
export function cellDetail(row, cell, locale = 'en-US') {
  return {
    head: `${row.label.replace(' (live)', '')}, ${day(cell.start, locale)} ${hm(cell.start, locale)} to ${hm(cell.end, locale)}.`,
    body: `${plural(cell.activity, 'request')}, ${cellText('cost', cell)}, ${plural(cell.warnings, 'warning')}, ${plural(cell.errors, 'error')}.`,
  }
}

/** "Open turns for Main agent, this window ->" (or all turns when nothing is selected). */
export const drillText = (row) => (row ? `Open turns for ${row.label.replace(' (live)', '')}, this window →` : 'Open all turns →')

/** Rows (by agent run id) with a live held request, from the proxy's paused list: Set of run ids. */
export function heldRowIds(paused) {
  return new Set((Array.isArray(paused) ? paused : []).filter((h) => h && h.run_id).map((h) => h.run_id))
}
export const HEAT_HINT = 'Click a cell to pin it. Pinned cells open that agent\'s requests for that window in Turns. Levels are relative to the busiest cell in this run, so the numbers in the line above are the real values.'
