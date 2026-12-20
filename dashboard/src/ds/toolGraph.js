// Pure model of the run "Agents, tools and MCP" graph. Input: /api/runs/{id}/tool-graph rows (per agent run x tool,
// plus per agent run x MCP server) and the /api/runs/{id}/agents rows. Metrics that have no source are null, never 0.

export const GRAPH_METRICS = [
  { id: 'p50', label: 'Latency P50' },
  { id: 'p95', label: 'Latency P95' },
  { id: 'p99', label: 'Latency P99' },
  { id: 'errors', label: 'Error rate' },
  { id: 'cost', label: 'Cost' },
  { id: 'quality', label: 'Quality (not scored)' },
]
export const MAX_TOOL_NODES = 24

const n = v => (Number.isFinite(Number(v)) ? Number(v) : 0)
const nz = v => (v === null || v === undefined || !Number.isFinite(Number(v)) ? null : Number(v))

/** Value of a metric for a node or edge; null = no data (the UI says why, see metricNote). */
export function metricValue(x, metric) {
  if (!x) return null
  if (metric === 'p50') return nz(x.p50_ms)
  if (metric === 'p95') return nz(x.p95_ms)
  if (metric === 'p99') return nz(x.p99_ms)
  if (metric === 'errors') return x.tracked_calls ? n(x.errors) / n(x.tracked_calls) : null
  if (metric === 'cost') return x.type === 'agent' ? nz(x.cost_usd) : null
  return null // quality and class: not recorded per node
}

export function metricNote(metric) {
  if (metric === 'cost') return 'Cost is recorded per agent (LLM calls); tool and MCP calls carry no cost.'
  if (metric === 'quality') return 'Quality is not scored per agent or tool.'
  if (metric === 'class') return 'The data class of what a node handled is not recorded yet.'
  if (metric === 'errors') return 'Error rate counts only calls whose outcome was recorded.'
  return 'Duration of ended calls; a node used by several agents shows its slowest agent.'
}

export function fmtMetric(v, metric) {
  if (v === null || v === undefined) return metric === 'quality' ? 'not scored' : metric === 'class' ? 'class not captured' : 'needs data'
  if (metric === 'errors') return `${Math.round(v * 1000) / 10}%`
  if (metric === 'cost') return v < 0.01 ? '<$0.01' : `$${v.toFixed(2)}`
  return v >= 1000 ? `${(v / 1000).toFixed(v >= 10000 ? 0 : 1)} s` : `${Math.round(v)} ms`
}

const stat = () => ({ calls: 0, open: 0, errors: 0, tracked_calls: 0, p50_ms: null, p95_ms: null, p99_ms: null, max_ms: null })
const merge = (x, e) => {
  x.calls += e.calls; x.open += e.open; x.errors += e.errors; x.tracked_calls += e.tracked_calls
  for (const k of ['p50_ms', 'p95_ms', 'p99_ms', 'max_ms']) if (e[k] !== null && (x[k] === null || e[k] > x[k])) x[k] = e[k]
}

/**
 * -> {nodes:[{id,type:'agent'|'tool'|'mcp',label,calls,...stats}], edges:[{from,to,type:'call'|'delegate',calls,...stats}], hidden}
 * Agents come from `agents` (kind main/subagent/side); tools are the non-MCP names, MCP servers the `server` rows.
 */
export function buildToolGraph(rows, agents, { maxTools = MAX_TOOL_NODES } = {}) {
  const ag = Array.isArray(agents) ? agents : []
  const nodes = new Map()
  const edges = []
  for (const a of ag) {
    nodes.set(a.run_id, { id: a.run_id, type: 'agent', label: a.kind === 'main' ? 'main' : (a.name || a.agent_type || 'subagent'), kind: a.kind,
      depth: n(a.depth), cost_usd: nz(a.cost_usd), running: !!a.running, agentStatus: a.status, ...stat() })
    if (a.parent_id) edges.push({ from: a.parent_id, to: a.run_id, type: 'delegate', ...stat(), calls: 1 })
  }
  const targets = new Map()
  const target = (type, key, label) => {
    const id = `${type}:${key}`
    if (!targets.has(id)) targets.set(id, { id, type, label, ...stat() })
    return targets.get(id)
  }
  for (const r of Array.isArray(rows) ? rows : []) {
    const from = nodes.get(r.run_id)
    if (!from) continue
    const isServer = r.group === 'server'
    if (!isServer && r.server) continue // an MCP tool: counted through its server row
    const t = isServer ? target('mcp', r.server, r.server) : target('tool', r.name, r.name)
    const e = { from: r.run_id, to: t.id, type: 'call', calls: n(r.calls), open: n(r.open), errors: n(r.errors), tracked_calls: n(r.tracked_calls),
      p50_ms: nz(r.p50_ms), p95_ms: nz(r.p95_ms), p99_ms: nz(r.p99_ms), max_ms: nz(r.max_ms) }
    edges.push(e)
    merge(t, e); merge(from, e)
  }
  const list = [...targets.values()].sort((a, b) => b.calls - a.calls || a.label.localeCompare(b.label))
  const shown = list.slice(0, maxTools)
  const keep = new Set([...nodes.keys(), ...shown.map(t => t.id)])
  return { nodes: [...nodes.values(), ...shown], edges: edges.filter(e => keep.has(e.from) && keep.has(e.to)), hidden: list.length - shown.length }
}

/** Slowest (by P95) and most error-prone tool / MCP node; null when no node qualifies. */
export function callouts(graph) {
  const tools = graph.nodes.filter(x => x.type !== 'agent')
  const slow = tools.filter(x => x.p95_ms !== null).sort((a, b) => b.p95_ms - a.p95_ms)[0] || null
  const bad = tools.filter(x => x.errors > 0 && x.tracked_calls > 0)
    .sort((a, b) => b.errors / b.tracked_calls - a.errors / a.tracked_calls || b.errors - a.errors)[0] || null
  return { slowest: slow, errorProne: bad }
}

/** Calls of an MCP server's tools, from the raw rows (the graph draws the server only). */
export function serverTools(rows, server) {
  const by = new Map()
  for (const r of Array.isArray(rows) ? rows : []) {
    if (r.group !== 'tool' || r.server !== server) continue
    const x = by.get(r.name) || { name: r.name, calls: 0, errors: 0, tracked_calls: 0 }
    x.calls += n(r.calls); x.errors += n(r.errors); x.tracked_calls += n(r.tracked_calls)
    by.set(r.name, x)
  }
  return [...by.values()].sort((a, b) => b.calls - a.calls)
}

/** Column layout: agents (depth-first order) on the left, tool / MCP nodes by calls on the right. */
export function layout(graph, { rowH = 54, agentX = 20, toolX = 420, w = 150, h = 40 } = {}) {
  const agents = graph.nodes.filter(x => x.type === 'agent')
  const kids = new Map()
  for (const e of graph.edges) if (e.type === 'delegate') kids.set(e.from, [...(kids.get(e.from) || []), e.to])
  const order = []
  const seen = new Set()
  const walk = id => { if (seen.has(id)) return; seen.add(id); order.push(id); (kids.get(id) || []).forEach(walk) }
  const children = new Set(graph.edges.filter(e => e.type === 'delegate').map(e => e.to))
  agents.filter(a => !children.has(a.id)).forEach(a => walk(a.id))
  agents.forEach(a => walk(a.id))
  const pos = {}
  const byId = new Map(agents.map(a => [a.id, a]))
  order.forEach((id, i) => { pos[id] = { x: agentX + Math.min(byId.get(id).depth, 3) * 24, y: 16 + i * rowH, w, h } })
  const tools = graph.nodes.filter(x => x.type !== 'agent')
  tools.forEach((t, i) => { pos[t.id] = { x: toolX, y: 16 + i * rowH, w, h } })
  return { pos, width: toolX + w + 20, height: 32 + Math.max(order.length, tools.length) * rowH }
}

// ---- declutter and controls (wireframe: Run - Execution graph) ----

/** The 'Colour and label by' choices. `latency` uses the percentile picked next to it (p50, p95, p99). */
export const COLOUR_BY = [
  { id: 'latency', label: 'Latency' },
  { id: 'errors', label: 'Error rate' },
  { id: 'quality', label: 'Quality' },
  { id: 'cost', label: 'Cost' },
  { id: 'class', label: 'Data class' },
]
export const PERCENTILES = [{ id: 'p50', label: 'P50' }, { id: 'p95', label: 'P95' }, { id: 'p99', label: 'P99' }]
/** Subagent depth choices; null = every depth. */
export const DEPTHS = [{ id: 0, label: 'Main only' }, { id: 1, label: 'Depth 1' }, { id: 2, label: 'Depth 2' }, { id: null, label: 'All depths' }]
export const MIN_CALLS_OPTIONS = [1, 2, 3, 5, 10, 20, 50]
export const EDGE_LABEL_TOP = 12
export const SHOW_MORE_STEP = 12

/** Metric id used by metricValue for a colour choice and percentile. */
export const metricOf = (colour, pct = 'p95') => (colour === 'latency' ? pct : colour)

export const edgeKey = e => `${e.type}:${e.from}>${e.to}`

/** Smallest option of MIN_CALLS_OPTIONS that leaves at most `target` call edges; 1 when the graph is small already. */
export function suggestMinCalls(graph, target = 40) {
  const calls = (graph ? graph.edges : []).filter(e => e.type === 'call').map(e => e.calls)
  if (calls.length <= target) return 1
  for (const t of MIN_CALLS_OPTIONS) if (calls.filter(c => c >= t).length <= target) return t
  return MIN_CALLS_OPTIONS[MIN_CALLS_OPTIONS.length - 1]
}

/**
 * The part of a graph to draw. depth: deepest subagent shown (null = all); minCalls: call edges below it are dropped and
 * tool / MCP nodes left without an edge go with them; maxTools: at most this many tool / MCP nodes (most called first).
 * -> {nodes, edges, hidden: {lowCalls, cap, depth}} (counts of tool nodes / agents left out and why).
 */
export function filterGraph(graph, { depth = null, minCalls = 1, maxTools = MAX_TOOL_NODES } = {}) {
  const g = graph || { nodes: [], edges: [] }
  const agents = g.nodes.filter(x => x.type === 'agent')
  const keptAgents = agents.filter(a => depth === null || depth === undefined || a.depth <= depth)
  const agentIds = new Set(keptAgents.map(a => a.id))
  const toolNodes = g.nodes.filter(x => x.type !== 'agent')
  const fromKept = g.edges.filter(e => e.type === 'call' && agentIds.has(e.from))
  const strong = fromKept.filter(e => e.calls >= minCalls)
  const reached = new Set(strong.map(e => e.to))
  const reachable = toolNodes.filter(t => reached.has(t.id)).sort((a, b) => b.calls - a.calls || a.label.localeCompare(b.label))
  const shown = reachable.slice(0, Math.max(0, maxTools))
  const shownIds = new Set(shown.map(t => t.id))
  const everReached = new Set(fromKept.map(e => e.to))
  const edges = g.edges.filter(e => (e.type === 'call' ? agentIds.has(e.from) && e.calls >= minCalls && shownIds.has(e.to) : agentIds.has(e.from) && agentIds.has(e.to)))
  return {
    nodes: [...keptAgents, ...shown], edges,
    hidden: { lowCalls: toolNodes.filter(t => everReached.has(t.id) && !reached.has(t.id)).length, cap: reachable.length - shown.length, depth: agents.length - keptAgents.length },
  }
}

/** Keys of the edges that get a text label: the selected node's call edges plus the `top` most called; all when showAll. */
export function labelledEdges(edges, { top = EDGE_LABEL_TOP, selectedId = '', showAll = false } = {}) {
  const calls = (Array.isArray(edges) ? edges : []).filter(e => e.type === 'call')
  if (showAll) return new Set(calls.map(edgeKey))
  const out = new Set([...calls].sort((a, b) => b.calls - a.calls || edgeKey(a).localeCompare(edgeKey(b))).slice(0, top).map(edgeKey))
  if (selectedId) for (const e of calls) if (e.from === selectedId || e.to === selectedId) out.add(edgeKey(e))
  return out
}

/** Agent to agent handoff edges from /api/runs/{id}/handoffs notes (a file one agent wrote and another read), counted per pair. */
export function handoffEdges(notes, agentIds) {
  const ids = new Set(agentIds || [])
  const by = new Map()
  for (const x of Array.isArray(notes) ? notes : []) {
    if (!x || !x.writer_run_id || !x.reader_run_id || x.writer_run_id === x.reader_run_id) continue
    if (!ids.has(x.writer_run_id) || !ids.has(x.reader_run_id)) continue
    const k = `${x.writer_run_id}>${x.reader_run_id}`
    const e = by.get(k) || { from: x.writer_run_id, to: x.reader_run_id, type: 'handoff', calls: 0, errors: 0 }
    e.calls += 1
    by.set(k, e)
  }
  return [...by.values()]
}

/** Tags of a node, in the order the wireframe prints them: LIVE, Slowest, Most errors. (Suspected is not recorded.) */
export function nodeTags(node, co) {
  const out = []
  if (node && node.running) out.push('LIVE')
  if (co && co.slowest && co.slowest.id === node.id) out.push('Slowest')
  if (co && co.errorProne && co.errorProne.id === node.id) out.push('Most errors')
  return out
}

/** 'L2  P95 1.2 s': the level and the value as printed in a node. */
export function nodeText(level, valueText) {
  return level === null || level === undefined ? valueText : `L${level}  ${valueText}`
}

/** The tool a callout would act on: only tool and MCP nodes can be paused. */
export const canPauseNode = node => !!node && node.type !== 'agent'
