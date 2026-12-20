// The "Pipeline across runs" graph for one run, one session or one agent (components/PipelineGraphCard.jsx). The graph, its
// colours and the stage click-through are the Overview's; only the scope differs. The server decides the run set (Rust
// `pipeline_scope`) and answers `{scope, range, since, graph}`; this file builds the URLs and the honest state line.

// range id, label: the same ids the server accepts (dashboard/pipeline_scope.py RANGES); "all" is the scope's whole life.
export const PIPELINE_RANGES = [['24h', 'Last 24 hours'], ['7d', 'Last 7 days'], ['30d', 'Last 30 days'], ['all', 'Whole life']]
export const DEFAULT_PIPELINE_RANGE = 'all'

const NOUN = { run: 'run', runs: 'selection of runs', session: 'Session ID', agent: 'agent' }
export const nounOf = (kind) => NOUN[kind] || 'scope'

// spec: { base: '/api/scope/pipeline' | '/api/w/<ws>/agent-registry/<name>/pipeline', params: { run } | { session } | { application } }
export function pipelineUrls(spec, range, component) {
  const q = new URLSearchParams()
  for (const [k, v] of Object.entries(spec.params || {})) if (v) q.set(k, String(v))
  q.set('range', range || DEFAULT_PIPELINE_RANGE)
  const graph = `${spec.base}-graph?${q}`
  if (!component) return { graph }
  const f = new URLSearchParams(q)
  f.set('component', component)
  return { graph, fired: `${spec.base}-fired?${f}` }
}

// What the card shows for an answer: 'empty' (no runs, or nothing traced in the range: said with its reason) or 'ok'.
export function pipelineView(doc, kind) {
  const noun = nounOf(kind)
  if (!doc || typeof doc !== 'object') return { state: 'empty', reason: `no pipeline data for this ${noun}`, nodes: [], requests: 0, note: '' }
  const g = doc.graph && typeof doc.graph === 'object' ? doc.graph : null
  const sc = doc.scope || {}
  const requests = g && Number.isFinite(g.requests) ? g.requests : 0
  const note = sc.truncated ? `Showing the newest runs only (${sc.runs} in this ${noun}).` : ''
  if (!g || requests === 0) {
    const inRange = doc.range && doc.range !== 'all' ? ' in the selected range' : ''
    return { state: 'empty', reason: `no pipeline data for this ${noun}${inRange}`, nodes: [], requests: 0, note }
  }
  return { state: 'ok', reason: '', nodes: Array.isArray(g.nodes) ? g.nodes : [], requests, note }
}
