// Runs heatmap extras (wireframe RunsHeatmap): headline from the run rows, Compare-runs on a shared time axis built from the
// selected runs' own /requests, group by Run / Agent, Compare 2 runs with a difference row, state badges. Pure.
import { heatLevel } from './heat.js'

const n = (v) => (Number.isFinite(Number(v)) ? Number(v) : 0)
const plural = (k, w) => `${k} ${w}${k === 1 ? '' : 's'}`
const ms = (iso) => { const t = Date.parse(iso); return Number.isFinite(t) ? t : null }

export const COMPARE_BUCKETS = 24
export const COMPARE_GROUPS = [
  { id: 'run', label: 'Run' }, { id: 'agent', label: 'Agent' },
  { id: 'ns', label: 'Namespace', disabled: true, reason: 'Run rows carry no namespace yet', capture: 'rsh-namespace' },
]
export const COMPARE_MODES = [{ id: 'side', label: 'Side by side' }, { id: 'diff', label: 'Compare 2 runs' }]

/** Active / Finished word for a run row (the proxy's warm-session flag). */
export const runStateWord = (run) => (run && run.active ? 'Active' : 'Finished')

/** Headline sentence for the Heatmap tab from the run rows and the grid: "42 runs in the last 7 days by 3 agents. $120.40,
    55 warnings, 4 errors. 2 active now. Busiest: claude-code, Nov 1." `grid` is heatGrid() output (busiest cell by value). */
export function runsHeadline(runs, grid, windowLabel, locale = 'en-US') {
  const list = Array.isArray(runs) ? runs : []
  if (!list.length) return ''
  const agents = new Set(list.map((r) => r.client || r.agent_name || 'unknown'))
  const cost = list.reduce((s, r) => s + n(r.total_cost_usd), 0)
  const warnings = list.reduce((s, r) => s + n(r.total_warnings), 0)
  const errors = list.reduce((s, r) => s + n(r.errors), 0)
  const active = list.filter((r) => r.active).length
  const parts = [`${plural(list.length, 'run')} in the last ${windowLabel} by ${plural(agents.size, 'agent')}.`,
    `$${cost.toFixed(2)}, ${plural(Math.round(warnings), 'warning')}, ${plural(Math.round(errors), 'error')}.`, `${active} active now.`]
  let best = null
  for (const r of grid && grid.rows ? grid.rows : []) r.cells.forEach((c, i) => { if (c.value > 0 && (!best || c.value > best.v)) best = { v: c.value, row: r, col: grid.cols[i] } })
  if (best) parts.push(`Busiest: ${best.row.label}, ${new Date(best.col).toLocaleDateString(locale, { month: 'short', day: 'numeric' })}.`)
  return parts.join(' ')
}

/** Shared time axis over the selected runs (start of the first to the last activity), in `count` equal buckets. */
export function sharedAxis(runs, count = COMPARE_BUCKETS) {
  const spans = (Array.isArray(runs) ? runs : []).map((r) => {
    const s = ms(r.started_at)
    return s === null ? null : [s, Math.max(s, ms(r.family_ended_at) || ms(r.ended_at) || s)]
  }).filter(Boolean)
  if (!spans.length) return { start: 0, end: 0, step: 0, buckets: [] }
  const start = Math.min(...spans.map((x) => x[0]))
  const end = Math.max(...spans.map((x) => x[1]))
  const step = Math.max(1000, Math.ceil((end - start + 1) / count))
  return { start, end, step, buckets: Array.from({ length: count }, (_, i) => ({ start: start + i * step, end: start + (i + 1) * step })) }
}

/** Per-bucket series of one run's requests on the axis: {activity, cost, warnings, errors}, each an array per bucket. */
export function requestSeries(requests, axis) {
  const k = axis.buckets.length
  const o = { activity: Array(k).fill(0), cost: Array(k).fill(0), warnings: Array(k).fill(0), errors: Array(k).fill(0) }
  if (!k) return o
  for (const r of Array.isArray(requests) ? requests : []) {
    const t = ms(r && r.created_at)
    if (t === null || t < axis.start) continue
    const i = Math.min(k - 1, Math.floor((t - axis.start) / axis.step))
    o.activity[i] += 1; o.cost[i] += n(r.cost_usd)
    if (r.warned || r.blocked) o.warnings[i] += 1
    if (r.error) o.errors[i] += 1
  }
  return o
}

const sumSeries = (list, k) => {
  const o = { activity: Array(k).fill(0), cost: Array(k).fill(0), warnings: Array(k).fill(0), errors: Array(k).fill(0) }
  for (const s of list) for (const m of Object.keys(o)) s[m].forEach((v, i) => { o[m][i] += v })
  return o
}

/** Rows of the compare grid. items: [{run, series}]. group 'run' -> one row per run; 'agent' -> runs of one agent summed.
    'ns' has no source (see capture item rsh-namespace) and falls back to runs. -> [{key, name, live, runCount, runIds, series}] */
export function compareRows(items, group, labelOf, k) {
  const list = Array.isArray(items) ? items : []
  if (group === 'agent') {
    const by = new Map()
    for (const it of list) {
      const key = it.run.agent_name || it.run.client || 'unknown agent'
      if (!by.has(key)) by.set(key, [])
      by.get(key).push(it)
    }
    return [...by.entries()].map(([key, mem]) => ({ key, name: `${key}${mem.some((m) => m.run.active) ? ' (live)' : ''} · ${plural(mem.length, 'run')}`, live: mem.some((m) => m.run.active),
      runCount: mem.length, runIds: mem.map((m) => m.run.run_id), series: sumSeries(mem.map((m) => m.series), k) }))
  }
  return list.map((it) => ({ key: it.run.run_id, name: `${labelOf(it.run)}${it.run.active ? ' (live)' : ''}`, live: !!it.run.active, runCount: 1, runIds: [it.run.run_id], series: it.series }))
}

/** Difference row of two series for a metric, in levels (A minus B), levels taken against the largest value of the two. */
export function levelDiffRow(a, b, metric) {
  const max = Math.max(1e-9, ...a[metric], ...b[metric])
  return a[metric].map((v, i) => heatLevel(v, max) - heatLevel(b[metric][i], max))
}
export const diffText = (d) => (d > 0 ? `+${d}` : String(d))
export const diffAria = (d, hoursText) => `Difference ${hoursText}: ${d === 0 ? 'same level' : d > 0 ? `A higher by ${d}` : `B higher by ${-d}`}`

/** Selection note under the run list and whether Compare 2 runs is possible. */
export function selectionNote(count, mode) {
  const can = count === 2
  const base = `${count} selected. `
  if (mode === 'diff' && !can) return `${base}Compare 2 runs needs exactly 2 selected: showing side by side.`
  return base + (can ? 'Exactly 2 selected: Compare 2 runs is available.' : 'Select exactly 2 to compare them.')
}
export const effectiveMode = (count, mode) => (mode === 'diff' && count === 2 ? 'diff' : 'side')

/** The legend note line under the grid. */
export const compareFlagLegend = (diff) => (diff ? '+n / -n = A or B higher by n levels · (live) = still running' : '(live) = still running, can be paused')

/** Column head for the shared axis: "d2 14:00" at the first column and at each new day, otherwise the hour. */
export function axisHead(axis, i, locale = 'en-US') {
  const b = axis.buckets[i]
  if (!b) return ''
  const d = (t) => new Date(t)
  const time = d(b.start).toLocaleTimeString(locale, { hour: '2-digit', minute: '2-digit', hour12: false })
  const newDay = i === 0 || d(b.start).toDateString() !== d(axis.buckets[i - 1].start).toDateString()
  return newDay ? `${d(b.start).toLocaleDateString(locale, { month: 'short', day: 'numeric' })} ${time}` : time
}
