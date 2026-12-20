// Run heatmap: rows = the run's agents, columns = time buckets derived from the request timestamps.
export const HEAT_METRICS = [
  { id: 'activity', label: 'Activity', unit: 'requests' },
  { id: 'cost', label: 'Cost', unit: 'USD' },
  { id: 'warnings', label: 'Warnings', unit: 'warned or blocked requests' },
  { id: 'errors', label: 'Errors', unit: 'errored requests' },
]
export const HEAT_BUCKETS = 12
export const HEAT_ROW_CAP = 40
const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : 0)

/** Bucket edges [{start, end}] (ms; end exclusive) from the earliest to the latest request. */
export function timeBuckets(requests, count = HEAT_BUCKETS) {
  const ts = (Array.isArray(requests) ? requests : []).map((r) => Date.parse((r && r.created_at) || '')).filter((t) => !isNaN(t))
  if (!ts.length) return []
  const lo = Math.min(...ts), hi = Math.max(...ts)
  if (hi === lo) return [{ start: lo, end: lo + 1000 }]
  const step = Math.ceil((hi - lo + 1) / count)
  const out = []
  for (let i = 0; i < count; i++) {
    const start = lo + i * step
    if (start > hi) break
    out.push({ start, end: start + step })
  }
  return out
}

/** Label of an agent row; '(live)' only when the agents payload marks it running. */
export function agentRowLabel(a) {
  const base = a.kind === 'main' ? 'main' : (a.name || a.title || String(a.run_id || '').slice(0, 8) || 'agent')
  return a.running ? `${base} (live)` : base
}

/** {buckets, rows: [{id, label, live, cells: [{start, end, activity, cost, warnings, errors}]}], max, unattributed}.
    Requests without a run id, or of an agent the payload does not list, count as `unattributed` (not drawn). */
export function buildHeat(requests, agents) {
  const buckets = timeBuckets(requests)
  const rows = (Array.isArray(agents) ? agents : []).map((a) => ({ id: a.run_id, label: agentRowLabel(a), live: !!a.running,
    cells: buckets.map((b) => ({ start: b.start, end: b.end, activity: 0, cost: 0, warnings: 0, errors: 0 })) }))
  const idx = new Map(rows.map((r, i) => [r.id, i]))
  let unattributed = 0
  for (const r of Array.isArray(requests) ? requests : []) {
    const t = Date.parse((r && r.created_at) || '')
    const ri = idx.get(r && r.run_id)
    if (ri === undefined || isNaN(t) || !buckets.length) { unattributed++; continue }
    let bi = buckets.findIndex((b) => t >= b.start && t < b.end)
    if (bi < 0) bi = buckets.length - 1
    const c = rows[ri].cells[bi]
    c.activity += 1
    c.cost += num(r.cost_usd)
    if (r.warned || r.blocked) c.warnings += 1
    if (r.error) c.errors += 1
  }
  const max = { activity: 0, cost: 0, warnings: 0, errors: 0 }
  for (const r of rows) for (const c of r.cells) for (const k of Object.keys(max)) max[k] = Math.max(max[k], c[k])
  return { buckets, rows, max, unattributed }
}

/** Query of a cell's link into the Turns view, filtered to the agent and the bucket. */
export function cellTurnsQuery(row, cell) {
  return { agent: row.id, from: String(cell.start), to: String(cell.end) }
}

/** Plain text of one cell's value for the metric (tooltip / detail). */
export function cellText(metric, cell) {
  if (metric === 'cost') return `$${cell.cost < 0.01 && cell.cost > 0 ? cell.cost.toFixed(4) : cell.cost.toFixed(2)}`
  return String(cell[metric])
}

/** Guide for the active metric: what a hot cell means. */
export function heatGuide(metric, heat) {
  if (!heat.buckets.length) return { healthy: true, answers: 'No requests recorded for this run yet.', watch: '' }
  const hot = heat.max[metric] > 0
  const answers = { activity: 'When each agent was working.', cost: 'Which agent spent the most, and when.',
    warnings: 'Where the guard warned or blocked.', errors: 'Where requests failed.' }[metric]
  const watch = { activity: 'One agent dominating the run, or a long quiet stretch.', cost: 'A dark red cell: a cost spike worth opening.',
    warnings: 'Any cell above 0.', errors: 'Any cell above 0.' }[metric]
  return { healthy: metric === 'activity' || metric === 'cost' || !hot, answers, watch }
}
