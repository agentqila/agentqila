// Pure helpers for the Runs heatmap, run comparison and agent-to-agent views. Input is the /api/runs rows (and, for
// delegation, the /api/runs/{id}/agents trees). Nothing is invented: a figure with no source is null / left out.
import { heatLevel } from './heat.js'

export const HEAT_METRICS = [
  { id: 'activity', label: 'Activity', unit: 'runs active' },
  { id: 'cost', label: 'Cost', unit: 'USD (lifetime, at run start)' },
  { id: 'warnings', label: 'Warnings', unit: 'warnings (at run start)' },
  { id: 'errors', label: 'Errors', unit: 'errors (at run start)' },
]
export const HEAT_ROWS = [
  { id: 'client', label: 'Agents (by client)' },
  { id: 'run', label: 'Runs' },
  { id: 'model', label: 'Models' },
]
export const HEAT_BUCKETS = [{ id: 'hour', label: 'Hours', ms: 3600e3 }, { id: 'day', label: 'Days', ms: 86400e3 }]
export const MAX_ROWS = 40
export const MAX_COLS = 96

const n = v => (Number.isFinite(Number(v)) ? Number(v) : 0)
const ms = iso => { const t = Date.parse(iso); return Number.isFinite(t) ? t : null }
const bucketMs = id => (HEAT_BUCKETS.find(b => b.id === id) || HEAT_BUCKETS[0]).ms

/** Bucket starts (UTC-aligned) covering [sinceMs, untilMs]; at most MAX_COLS, the newest ones. */
export function bucketStarts(sinceMs, untilMs, bucket) {
  const step = bucketMs(bucket)
  const first = Math.floor(sinceMs / step) * step
  const out = []
  for (let t = first; t <= untilMs; t += step) out.push(t)
  return out.length > MAX_COLS ? out.slice(out.length - MAX_COLS) : out
}

export const runLabel = run => String(run.title || run.agent_name || '').slice(0, 60) || String(run.run_id).slice(0, 8)

export function rowKeyOf(run, rowBy) {
  if (rowBy === 'run') return String(run.run_id)
  if (rowBy === 'model') return String(run.model || 'unknown model').replace('claude-', '')
  return String(run.client || 'unknown client')
}

/** Value one run adds to the metric (activity is counted per bucket instead). */
export function runMetric(run, metric) {
  if (metric === 'cost') return n(run.total_cost_usd)
  if (metric === 'warnings') return n(run.total_warnings)
  if (metric === 'errors') return n(run.errors)
  return 1
}

/**
 * Heat grid. Activity: runs live in the bucket (their start..last-activity span overlaps it). Cost / Warnings / Errors:
 * the run's lifetime figure placed at the bucket where it started (per-hour figures are not recorded per run).
 * -> {cols:[t], rows:[{key,label,total,live,allRunIds,cells:[{value,runIds}]}], max, outside, hidden, hasData}
 * `live`: a run of the row is active now (the run row's `active` from the proxy's warm sessions).
 */
export function heatGrid(runs, { rowBy = 'client', metric = 'activity', bucket = 'hour', sinceMs, untilMs } = {}) {
  const step = bucketMs(bucket)
  const cols = bucketStarts(sinceMs, untilMs, bucket)
  const idx = new Map(cols.map((t, i) => [t, i]))
  const rows = new Map()
  let outside = 0
  for (const run of Array.isArray(runs) ? runs : []) {
    if (!run || !run.run_id) continue
    const start = ms(run.started_at)
    if (start === null) continue
    const end = Math.max(start, ms(run.family_ended_at) || ms(run.ended_at) || start)
    const key = rowKeyOf(run, rowBy)
    const row = rows.get(key) || { key, label: rowBy === 'run' ? runLabel(run) : key, total: 0, live: false, allRunIds: [], cells: cols.map(() => ({ value: 0, runIds: [] })) }
    rows.set(key, row)
    if (run.active) row.live = true
    row.allRunIds.push(run.run_id)
    if (metric === 'activity') {
      const a = Math.floor(start / step) * step
      const b = Math.floor(end / step) * step
      let hit = false
      for (let t = a; t <= b; t += step) {
        const i = idx.get(t)
        if (i === undefined) continue
        row.cells[i].value += 1; row.cells[i].runIds.push(run.run_id); row.total += 1; hit = true
      }
      if (!hit) outside += 1
    } else {
      const i = idx.get(Math.floor(start / step) * step)
      if (i === undefined) { outside += 1; continue }
      const v = runMetric(run, metric)
      row.cells[i].value += v; row.cells[i].runIds.push(run.run_id); row.total += v
    }
  }
  const all = [...rows.values()].filter(r => r.total > 0).sort((a, b) => b.total - a.total || a.label.localeCompare(b.label))
  const shown = all.slice(0, MAX_ROWS)
  const max = shown.reduce((m, r) => Math.max(m, ...r.cells.map(c => c.value)), 0)
  return { cols, rows: shown, max, outside, hidden: all.length - shown.length, hasData: shown.length > 0 }
}

/** Level of a cell (0-4) against the grid's max. */
export const cellLevel = (cell, max) => heatLevel(cell.value, max)

export function fmtCell(value, metric) {
  if (!value) return ''
  if (metric === 'cost') return value >= 100 ? `$${Math.round(value)}` : value >= 1 ? `$${value.toFixed(1)}` : `$${value.toFixed(2)}`
  return String(Math.round(value))
}

/** Compare lanes on one shared absolute time axis. -> {minMs, maxMs, lanes:[{run, startMs, endMs, left, width}]} (percent). */
export function compareLanes(runs) {
  const list = (Array.isArray(runs) ? runs : []).map(run => {
    const startMs = ms(run.started_at)
    if (startMs === null) return null
    return { run, startMs, endMs: Math.max(startMs, ms(run.family_ended_at) || ms(run.ended_at) || startMs) }
  }).filter(Boolean)
  if (!list.length) return { minMs: 0, maxMs: 0, lanes: [] }
  const minMs = Math.min(...list.map(l => l.startMs))
  const maxMs = Math.max(...list.map(l => l.endMs))
  const span = Math.max(1, maxMs - minMs)
  return { minMs, maxMs, lanes: list.map(l => ({ ...l, left: (l.startMs - minMs) / span * 100, width: Math.max(0.8, (l.endMs - l.startMs) / span * 100) })) }
}

export const DIFF_FIELDS = [
  { key: 'duration_s', label: 'Duration', kind: 'duration' },
  { key: 'turns', label: 'Turns', kind: 'count' },
  { key: 'subagents', label: 'Subagents', kind: 'count' },
  { key: 'total_cost_usd', label: 'Cost (lifetime)', kind: 'usd' },
  { key: 'total_cache_misses', label: 'Cache misses', kind: 'count' },
  { key: 'total_warnings', label: 'Warnings', kind: 'count' },
  { key: 'guard_blocks', label: 'Guard blocks', kind: 'count' },
]

/** Difference B - A per field. pct is null when A is 0 (no base to divide by). Fields missing on either side are skipped. */
export function diffRuns(a, b) {
  const out = []
  for (const f of DIFF_FIELDS) {
    if (a[f.key] === undefined || a[f.key] === null || b[f.key] === undefined || b[f.key] === null) continue
    const av = n(a[f.key]); const bv = n(b[f.key])
    out.push({ ...f, a: av, b: bv, delta: bv - av, pct: av ? (bv - av) / av * 100 : null })
  }
  return out
}

// ── delegation (agent trees from /api/runs/{id}/agents) ──

/** Node label of an agent in the delegation graph: the main agent by client, a subagent by its type. */
export function agentNodeLabel(agent, run) {
  if (agent.kind === 'main') return `main · ${(run && run.client) || 'agent'}`
  return agent.agent_type || 'subagent'
}

/**
 * Delegation edges across runs. trees: [{run, agents}] (agents: /agents payload rows). Side calls are not delegation.
 * -> {nodes:[{id,label,in,out,cost,runs,live}], edges:[{from,to,count,cost,failed,runIds}]}
 */
export function delegation(trees) {
  const nodes = new Map()
  const edges = new Map()
  const node = (label, agent) => {
    const x = nodes.get(label) || { id: label, label, in: 0, out: 0, cost: 0, runs: new Set(), live: false }
    nodes.set(label, x)
    if (agent && agent.running) x.live = true
    return x
  }
  for (const t of Array.isArray(trees) ? trees : []) {
    const agents = Array.isArray(t && t.agents) ? t.agents : []
    const byId = new Map(agents.map(a => [a.run_id, a]))
    for (const a of agents) {
      if (a.kind === 'side') continue
      const to = node(agentNodeLabel(a, t.run), a)
      to.runs.add(t.run.run_id)
      to.cost += n(a.cost_usd)
      const p = a.parent_id ? byId.get(a.parent_id) : null
      if (!p) continue
      const fromLabel = agentNodeLabel(p, t.run)
      const from = node(fromLabel, p)
      const k = `${fromLabel}\u0000${to.label}`
      const e = edges.get(k) || { from: fromLabel, to: to.label, count: 0, cost: 0, failed: 0, runIds: new Set() }
      e.count += 1; e.cost += n(a.cost_usd); e.failed += a.status === 'failed' ? 1 : 0; e.runIds.add(t.run.run_id)
      edges.set(k, e)
      from.out += 1; to.in += 1
    }
  }
  return {
    nodes: [...nodes.values()].map(x => ({ ...x, runs: x.runs.size })).sort((a, b) => b.out + b.in - (a.out + a.in) || a.label.localeCompare(b.label)),
    edges: [...edges.values()].map(e => ({ ...e, runIds: [...e.runIds] })).sort((a, b) => b.count - a.count || a.from.localeCompare(b.from)),
  }
}

/** Delegator x delegatee matrix from delegation edges. -> {rows, cols, cells: {`${row}\u0000${col}`: edge}, max}. */
export function delegationMatrix(edges) {
  const list = Array.isArray(edges) ? edges : []
  const rows = [...new Set(list.map(e => e.from))]
  const cols = [...new Set(list.map(e => e.to))]
  const cells = {}
  for (const e of list) cells[`${e.from}\u0000${e.to}`] = e
  return { rows, cols, cells, max: list.reduce((m, e) => Math.max(m, e.count), 0) }
}

/** Roots worth fetching an agent tree for: runs with subagents, most subagents first, capped. */
export function runsWithDelegation(runs, cap = 30) {
  return (Array.isArray(runs) ? runs : []).filter(r => r && n(r.subagents) > 0)
    .sort((a, b) => n(b.subagents) - n(a.subagents)).slice(0, cap)
}

/** Layered layout for the topology graph: column = longest delegation depth from a root (cycle-safe). -> {pos:{id:{x,y,w,h}}, width, height} */
export function topologyLayout(graph, { colW = 230, rowH = 74, w = 170, h = 50, pad = 16 } = {}) {
  const nodes = graph.nodes
  const level = new Map(nodes.map(x => [x.id, 0]))
  for (let pass = 0; pass < nodes.length; pass++) {
    let changed = false
    for (const e of graph.edges) {
      if (e.from === e.to) continue
      const want = level.get(e.from) + 1
      if (level.get(e.to) < want && want <= nodes.length) { level.set(e.to, want); changed = true }
    }
    if (!changed) break
  }
  const cols = new Map()
  for (const x of nodes) cols.set(level.get(x.id), [...(cols.get(level.get(x.id)) || []), x.id])
  const pos = {}
  let maxRows = 0
  for (const [lv, ids] of cols) {
    maxRows = Math.max(maxRows, ids.length)
    ids.forEach((id, i) => { pos[id] = { x: pad + lv * colW, y: pad + i * rowH, w, h } })
  }
  return { pos, width: pad * 2 + Math.max(0, cols.size - 1) * colW + w, height: pad * 2 + Math.max(0, maxRows - 1) * rowH + h }
}
