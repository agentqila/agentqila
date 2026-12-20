// Topology model: one graph of agents, subagent types, tools, MCP servers and models, built ONLY from data the dashboard
// already reads (GET /api/runs rows, /api/runs/{id}/agents trees, /api/runs/{id}/tool-graph rows). Nothing is invented:
// a figure with no source is null ("No data available" in the UI), never 0.
import { agentNodeLabel } from './runsHeat.js'

const n = v => (Number.isFinite(Number(v)) ? Number(v) : 0)
const posOrNull = v => (Number.isFinite(Number(v)) && v !== null && v !== '' ? Number(v) : null)

export const METRICS = [
  { id: 'cost', label: 'Cost' },
  { id: 'requests', label: 'Requests' },
  { id: 'latency', label: 'Latency' },
  { id: 'errors', label: 'Errors' },
  { id: 'tokens', label: 'Tokens' },
]
export const KINDS = {
  main: { tag: 'MAIN AGENT', short: 'main' },
  type: { tag: 'SUBAGENT TYPE', short: 'subagent type' },
  tool: { tag: 'TOOL', short: 'tool' },
  mcp: { tag: 'MCP SERVER', short: 'MCP server' },
  model: { tag: 'MODEL', short: 'model' },
}
export const NODE_W = 196
export const NODE_H = 60
export const MEMBER_ROWS = 8

export const mainId = client => `main:${client || 'agent'}`
export const typeId = label => `type:${label}`
export const modelId = m => `model:${m}`
export const toolId = t => `tool:${t}`
export const mcpId = s => `mcp:${s}`

const shortModel = m => String(m || '').replace(/^claude-/, '').replace(/-\d{8}$/, '')

function blank(id, kind, label) {
  return { id, kind, label, runIds: new Set(), requests: 0, cost: 0, tokens: 0, errors: 0, tracked: 0, calls: 0, durSum: 0, durN: 0,
    p95: null, live: false, flagged: 0, failed: 0, models: new Map(), tools: new Map(), members: [], derived: '', client: '' }
}
const bump = (map, key, req, cost, tok) => {
  const x = map.get(key) || { requests: 0, cost: 0, tokens: 0 }
  x.requests += req; x.cost += cost; x.tokens += tok
  map.set(key, x)
}

/** Subagent type of an agent row: its recorded agent_type, else grouped by model (derived, said so), else 'subagent'. */
export function subagentType(a) {
  if (a.agent_type) return { label: a.agent_type, derived: '' }
  if (a.model) return { label: `subagent · ${shortModel(a.model)}`, derived: 'type not recorded: grouped by model' }
  return { label: 'subagent', derived: 'type and model not recorded' }
}

/**
 * Full (unfiltered) graph.
 * @param runs  /api/runs rows (root runs)         @param trees [{run, agents}] from /api/runs/{id}/agents
 * @param toolRows [{run_id, rows}] from /api/runs/{id}/tool-graph (read lazily; may be empty)
 * @returns {{nodes: object[], edges: object[], hasTools: boolean}}
 */
export function buildTopology({ runs = [], trees = [], toolRows = [] } = {}) {
  const nodes = new Map()
  const edges = new Map()
  const node = (id, kind, label) => { let x = nodes.get(id); if (!x) { x = blank(id, kind, label); nodes.set(id, x) } return x }
  const edge = (from, to, kind) => {
    const k = `${from}>${to}|${kind}`
    let e = edges.get(k)
    if (!e) { e = { id: k, from, to, kind, count: 0, cost: 0, tokens: 0, errors: 0, failed: 0, p95: null, runIds: new Set() }; edges.set(k, e) }
    return e
  }
  const owner = new Map() // run id -> node id (main of its client, or its subagent type)
  const clientOf = new Map()

  // main agents: every root run in the window (own spend), grouped by client
  for (const r of Array.isArray(runs) ? runs : []) {
    if (!r || !r.run_id) continue
    const id = mainId(r.client)
    const m = node(id, 'main', agentNodeLabel({ kind: 'main' }, r))
    m.client = r.client || ''
    owner.set(r.run_id, id); clientOf.set(r.run_id, r.client || '')
    m.runIds.add(r.run_id)
    const tok = n(r.input_tokens) + n(r.cache_read_tokens) + n(r.cache_write_tokens) + n(r.output_tokens)
    m.requests += n(r.requests); m.cost += n(r.cost_usd); m.tokens += tok; m.errors += n(r.errors)
    const s = Date.parse(r.started_at); const e = Date.parse(r.ended_at)
    if (Number.isFinite(s) && Number.isFinite(e) && e >= s) { m.durSum += e - s; m.durN += 1 }
    if (n(r.guard_warnings) + n(r.guard_blocks) > 0) m.flagged += 1
    if (r.active) m.live = true
    if (r.model) { bump(m.models, r.model, n(r.requests), n(r.cost_usd), tok); const me = edge(id, modelId(r.model), 'model'); me.count += n(r.requests); me.cost += n(r.cost_usd); me.tokens += tok; me.runIds.add(r.run_id); node(modelId(r.model), 'model', r.model) }
  }

  // subagent types: agents of the read trees (the main agent of a tree is already counted above)
  for (const t of Array.isArray(trees) ? trees : []) {
    const agents = Array.isArray(t && t.agents) ? t.agents : []
    if (!t || !t.run) continue
    const byId = new Map(agents.map(a => [a.run_id, a]))
    const root = t.run
    const rootMain = mainId(root.client)
    if (!nodes.has(rootMain)) { const m = node(rootMain, 'main', agentNodeLabel({ kind: 'main' }, root)); m.client = root.client || '' }
    const idOf = a => {
      if (a.kind === 'main') return rootMain
      if (a.kind === 'side') return rootMain
      return typeId(subagentType(a).label)
    }
    for (const a of agents) {
      owner.set(a.run_id, idOf(a)); clientOf.set(a.run_id, root.client || '')
      if (a.kind !== 'subagent') continue
      const ty = subagentType(a)
      const x = node(typeId(ty.label), 'type', ty.label)
      x.derived = x.derived || ty.derived
      x.client = x.client || root.client || ''
      const tok = n(a.total_input_tokens) + n(a.output_tokens)
      x.runIds.add(a.run_id)
      x.requests += n(a.requests); x.cost += n(a.cost_usd); x.tokens += tok
      x.errors += n(a.tool_errors) + n(a.cc_errors); x.tracked += n(a.tracked_tool_calls); x.calls += n(a.tool_calls)
      if (Number.isFinite(Number(a.duration_s)) && a.duration_s !== null) { x.durSum += n(a.duration_s) * 1000; x.durN += 1 }
      if (a.running) x.live = true
      if (a.status === 'failed') x.failed += 1
      if (a.status === 'failed' || n(a.warned) + n(a.blocked) > 0) x.flagged += 1
      x.members.push({ run_id: a.run_id, label: a.name || a.title || a.run_id.slice(0, 8), cost: n(a.cost_usd), requests: n(a.requests), status: a.status || '', running: !!a.running, root: root.run_id })
      if (a.model) {
        bump(x.models, a.model, n(a.requests), n(a.cost_usd), tok); node(modelId(a.model), 'model', a.model)
        const me = edge(x.id, modelId(a.model), 'model'); me.count += n(a.requests); me.cost += n(a.cost_usd); me.tokens += tok; me.runIds.add(a.run_id)
      }
      const p = a.parent_id ? byId.get(a.parent_id) : null
      if (p) {
        const from = idOf(p)
        const e = edge(from, x.id, 'delegation')
        e.count += 1; e.cost += n(a.cost_usd); e.failed += a.status === 'failed' ? 1 : 0; e.tokens += tok; e.runIds.add(root.run_id)
      }
    }
  }

  // tools and MCP servers (lazy rows). A run with no owner (not in the runs list or a tree) is skipped, never guessed.
  let hasTools = false
  for (const t of Array.isArray(toolRows) ? toolRows : []) {
    for (const row of Array.isArray(t && t.rows) ? t.rows : []) {
      const own = owner.get(row.run_id)
      if (!own || !nodes.has(own)) continue
      hasTools = true
      const calls = n(row.calls); const errors = n(row.errors)
      const p95 = posOrNull(row.p95_ms)
      if (row.group === 'server') {
        const s = node(mcpId(row.server), 'mcp', row.server)
        s.calls += calls; s.requests += calls; s.errors += errors; s.tracked += n(row.tracked_calls); s.runIds.add(row.run_id)
        if (p95 !== null) s.p95 = Math.max(s.p95 || 0, p95)
        const e = edge(own, s.id, 'tool'); e.count += calls; e.errors += errors; e.runIds.add(row.run_id)
        if (p95 !== null) e.p95 = Math.max(e.p95 || 0, p95)
      } else if (row.server) {
        const s = node(mcpId(row.server), 'mcp', row.server)
        s.tools.set(row.name, (s.tools.get(row.name) || 0) + calls)
      } else {
        const tl = node(toolId(row.name), 'tool', row.name)
        tl.calls += calls; tl.requests += calls; tl.errors += errors; tl.tracked += n(row.tracked_calls); tl.runIds.add(row.run_id)
        if (p95 !== null) tl.p95 = Math.max(tl.p95 || 0, p95)
        const e = edge(own, tl.id, 'tool'); e.count += calls; e.errors += errors; e.runIds.add(row.run_id)
        if (p95 !== null) e.p95 = Math.max(e.p95 || 0, p95)
      }
      const o = nodes.get(own)
      if (o && row.group !== 'server') o.tools.set(row.server ? `${row.server}: ${row.name}` : row.name, (o.tools.get(row.server ? `${row.server}: ${row.name}` : row.name) || 0) + calls)
    }
  }

  for (const x of nodes.values()) x.members.sort((a, b) => b.cost - a.cost || a.label.localeCompare(b.label))
  return {
    nodes: [...nodes.values()].map(x => ({ ...x, runs: x.runIds.size, runIds: [...x.runIds] })),
    edges: [...edges.values()].map(e => ({ ...e, runIds: [...e.runIds] })),
    hasTools,
  }
}

/** Value of a node for a metric, in base units (usd, count, ms, tokens, error count). null = no source for this node. */
export function metricValue(x, metric) {
  switch (metric) {
    case 'cost': return x.kind === 'tool' || x.kind === 'mcp' ? null : x.cost
    case 'requests': return x.kind === 'tool' || x.kind === 'mcp' ? x.calls : x.requests
    case 'tokens': return x.kind === 'tool' || x.kind === 'mcp' ? null : x.tokens
    case 'errors': return x.errors
    case 'latency':
      if (x.kind === 'tool' || x.kind === 'mcp') return x.p95
      if (x.kind === 'model') return null
      return x.durN ? x.durSum / x.durN : null
    default: return null
  }
}
/** What the latency figure of this node is, so the number is never mistaken for another one. */
export const latencyKind = x => (x.kind === 'tool' || x.kind === 'mcp' ? 'P95 call time' : 'average run time')

export function fmtMs(ms) {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return '—'
  if (ms < 1000) return `${Math.round(ms)} ms`
  if (ms < 60000) return `${(ms / 1000).toFixed(1)} s`
  return `${(ms / 60000).toFixed(1)} min`
}
const fmtNum = v => (v >= 1e6 ? `${(v / 1e6).toFixed(1)}M` : v >= 1e4 ? `${(v / 1e3).toFixed(1)}k` : String(Math.round(v)))
/** The number printed in the node for the chosen metric ('—' when the metric has no source for it). */
export function fmtMetric(v, metric) {
  if (v === null || v === undefined) return '—'
  if (metric === 'cost') return v >= 100 ? `$${v.toFixed(0)}` : `$${v.toFixed(2)}`
  if (metric === 'latency') return fmtMs(v)
  if (metric === 'errors') return `${fmtNum(v)} err`
  if (metric === 'tokens') return `${fmtNum(v)} tok`
  return `${fmtNum(v)} req`
}
export const callsOf = x => (x.kind === 'tool' || x.kind === 'mcp' ? x.calls : x.requests)

/** Column of each node: main 0, subagent types by delegation depth (cycle-safe), then tools/MCP, then models; empty columns close up. */
export function assignColumns(nodes, edges) {
  const level = new Map(nodes.map(x => [x.id, 0]))
  const agents = nodes.filter(x => x.kind === 'main' || x.kind === 'type')
  const ids = new Set(agents.map(x => x.id))
  for (let pass = 0; pass <= agents.length; pass++) {
    let changed = false
    for (const e of edges) {
      if (e.kind !== 'delegation' || e.from === e.to || !ids.has(e.from) || !ids.has(e.to)) continue
      const want = level.get(e.from) + 1
      if (level.get(e.to) < want && want <= agents.length) { level.set(e.to, want); changed = true }
    }
    if (!changed) break
  }
  for (const x of agents) if (x.kind === 'type' && level.get(x.id) === 0) level.set(x.id, 1)
  const maxAgent = agents.reduce((m, x) => Math.max(m, level.get(x.id)), 0)
  const hasSat = nodes.some(x => x.kind === 'tool' || x.kind === 'mcp')
  for (const x of nodes) {
    if (x.kind === 'tool' || x.kind === 'mcp') level.set(x.id, maxAgent + 1)
    if (x.kind === 'model') level.set(x.id, maxAgent + (hasSat ? 2 : 1))
  }
  const used = [...new Set([...level.values()])].sort((a, b) => a - b)
  const remap = new Map(used.map((v, i) => [v, i]))
  return new Map(nodes.map(x => [x.id, remap.get(level.get(x.id))]))
}

/**
 * The visible graph: filters, search, cap (top `limit` by the metric), column + height per node.
 * opts: {metric, limit, minCalls, showTools, showMcp, onlyLive, onlyFlagged, q, expanded:Set, keep:string[]}
 * -> {nodes (with col, h, share, value, match), edges, total, hidden, matchCount, maxValue}
 */
export function selectGraph(full, opts = {}) {
  const { metric = 'cost', limit = 60, minCalls = 0, showTools = true, showMcp = true, onlyLive = false, onlyFlagged = false, q = '', expanded = new Set(), keep = [] } = opts
  const needle = String(q || '').trim().toLowerCase()
  let cand = full.nodes.filter(x => (x.kind !== 'tool' || showTools) && (x.kind !== 'mcp' || showMcp)
    && (!onlyLive || x.live) && (!onlyFlagged || x.flagged > 0) && callsOf(x) >= minCalls)
  const matches = new Set(needle ? cand.filter(x => x.label.toLowerCase().includes(needle) || x.kind.includes(needle)).map(x => x.id) : [])
  if (needle) {
    const near = new Set(matches)
    for (const e of full.edges) { if (matches.has(e.from)) near.add(e.to); if (matches.has(e.to)) near.add(e.from) }
    cand = cand.filter(x => near.has(x.id))
  }
  const total = cand.length
  const val = x => { const v = metricValue(x, metric); return v === null ? -1 : v }
  const pinned = new Set([...keep, ...matches])
  const ranked = [...cand].sort((a, b) => val(b) - val(a) || a.label.localeCompare(b.label))
  const kept = new Set(ranked.slice(0, Math.max(1, limit)).map(x => x.id))
  for (const id of pinned) if (cand.some(x => x.id === id)) kept.add(id)
  const vis = cand.filter(x => kept.has(x.id))
  const ids = new Set(vis.map(x => x.id))
  const edges = full.edges.filter(e => ids.has(e.from) && ids.has(e.to) && e.count >= minCalls)
  const cols = assignColumns(vis, edges)
  const maxValue = vis.reduce((m, x) => Math.max(m, metricValue(x, metric) || 0), 0)
  const out = vis.map(x => {
    const rows = x.kind === 'type' && expanded.has(x.id) ? Math.min(MEMBER_ROWS, x.members.length) + (x.members.length > MEMBER_ROWS ? 1 : 0) : 0
    const v = metricValue(x, metric)
    return { ...x, col: cols.get(x.id), h: NODE_H + (rows ? rows * 18 + 8 : 0), w: NODE_W, value: v, share: v === null || !maxValue ? 0 : v / maxValue,
      expanded: rows > 0, match: matches.has(x.id) }
  }).sort((a, b) => (b.value === null ? -1 : b.value) - (a.value === null ? -1 : a.value) || a.label.localeCompare(b.label))
  return { nodes: out, edges, total, hidden: total - out.length, matchCount: matches.size, maxValue }
}

/** Edge text, always the same figures: count, and cost or errors when they exist. */
export function edgeText(e) {
  const parts = [`×${e.count}`]
  if (e.kind !== 'tool' && e.cost) parts.push(e.cost >= 100 ? `$${e.cost.toFixed(0)}` : `$${e.cost.toFixed(2)}`)
  if (e.failed) parts.push(`${e.failed} failed`)
  if (e.errors) parts.push(`${e.errors} err`)
  return parts.join(' · ')
}

/** Top-k entries of a Map(name -> number | {requests}) by value. */
export function topEntries(map, k = 5, by = v => (typeof v === 'number' ? v : v.requests)) {
  return [...map.entries()].map(([name, v]) => ({ name, v, value: by(v) })).sort((a, b) => b.value - a.value).slice(0, k)
}

/** Clients present in the runs (for the client filter). */
export const clientsOf = runs => [...new Set((Array.isArray(runs) ? runs : []).map(r => r && r.client).filter(Boolean))].sort()

/** Runs to read tool/MCP rows for: the costliest roots, capped (each read is one indexed query). */
export const toolTargets = (runs, cap = 16) => (Array.isArray(runs) ? runs : []).filter(r => r && r.run_id && n(r.requests) + n(r.subagents) > 0)
  .sort((a, b) => n(b.total_cost_usd ?? b.cost_usd) - n(a.total_cost_usd ?? a.cost_usd)).slice(0, cap)

export const runLink = (id, tab = 'overview') => `/runs/${encodeURIComponent(id)}?tab=${tab}`
