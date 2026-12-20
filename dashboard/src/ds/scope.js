/* The shared SCOPE of the analytic views (Topology, Execution graph, Lineage, Heatmap, Data handled, Compression): one run, a few
   selected runs, one SESSION (the agent session that groups runs: cc_runs.session_id), or everything in a time range (optionally narrowed to a namespace or an agent/client). The scope lives
   in the URL so every view is deep-linkable. Pure functions, no React. */
export const RANGES = [
  { id: '24h', label: '24 hours', hours: 24 },
  { id: '7d', label: '7 days', hours: 168 },
  { id: '30d', label: '30 days', hours: 720 },
]
export const DEFAULT_RANGE = '7d'
export const MAX_SELECTED_RUNS = 20
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const isId = s => UUID.test(String(s || ''))
/* A session id as the agents record it (a UUID for Claude Code, otherwise a short token): never a path or free text. */
const SESSION = /^[A-Za-z0-9_.:-]{1,64}$/
export const isSessionId = s => SESSION.test(String(s || ''))
const get = (p, k) => (p && typeof p.get === 'function' ? p.get(k) : null) || ''

export const rangeOf = id => RANGES.find(r => r.id === id) || RANGES.find(r => r.id === DEFAULT_RANGE)
export const rangeHours = id => rangeOf(id).hours

/** URL params -> scope. Precedence: run, runs, session, namespace, agent, overall. Bad ids and ranges are dropped, never guessed. */
export function parseScope(params, { defaultRange = DEFAULT_RANGE } = {}) {
  const r = get(params, 'range') || get(params, 'window')
  const range = RANGES.some(x => x.id === r) ? r : defaultRange
  const run = get(params, 'run').toLowerCase()
  const runs = [...new Set(get(params, 'runs').split(',').map(s => s.trim().toLowerCase()).filter(isId))].slice(0, MAX_SELECTED_RUNS)
  const namespace = get(params, 'namespace')
  const agent = get(params, 'agent')
  const session = get(params, 'session')
  const base = { range, runId: '', runIds: [], sessionId: '', namespace: '', agent: '' }
  if (isId(run)) return { ...base, kind: 'run', runId: run, runIds: [run] }
  if (runs.length === 1) return { ...base, kind: 'run', runId: runs[0], runIds: runs }
  if (runs.length) return { ...base, kind: 'runs', runIds: runs }
  if (isSessionId(session)) return { ...base, kind: 'session', sessionId: session }
  if (namespace) return { ...base, kind: 'namespace', namespace }
  if (agent) return { ...base, kind: 'agent', agent }
  return { ...base, kind: 'overall' }
}

/** scope -> the scope's own params (range only when it matters). */
export function scopeParams(scope) {
  const s = scope || { kind: 'overall' }
  const p = new URLSearchParams()
  if (s.kind === 'run') p.set('run', s.runId)
  else if (s.kind === 'runs') p.set('runs', s.runIds.join(','))
  else if (s.kind === 'session') p.set('session', s.sessionId)
  else {
    if (s.range) p.set('range', s.range)
    if (s.kind === 'namespace') p.set('namespace', s.namespace)
    if (s.kind === 'agent') p.set('agent', s.agent)
  }
  return p
}

/** Put a scope into existing params (other params, such as tab or metric, are kept). */
export function withScope(params, scope) {
  const out = new URLSearchParams(params && params.toString ? params.toString() : '')
  for (const k of ['run', 'runs', 'session', 'range', 'window', 'namespace', 'agent']) out.delete(k)
  for (const [k, v] of scopeParams(scope)) out.set(k, v)
  return out
}

/** A link to a view for a scope: scopeUrl('/runs/topology', scope) -> /topology?run=ID. */
export function scopeUrl(path, scope, extra) {
  const p = scopeParams(scope)
  for (const [k, v] of Object.entries(extra || {})) if (v) p.set(k, v)
  const q = p.toString()
  return q ? `${path}?${q}` : path
}
/** A link to the Topology page that lands on a rendered graph: a run or selection is run-scoped; Overall must say so
    (`overall=1`), because a bare /topology is the run search. */
export function topologyUrl(scope, extra) {
  const base = scopeUrl('/runs/topology', scope, extra)
  if (scope && scope.kind !== 'overall') return base
  return base + (base.includes('?') ? '&' : '?') + 'overall=1'
}
export const runScope = (runId, range = DEFAULT_RANGE) => ({ kind: 'run', runId: String(runId).toLowerCase(), runIds: [String(runId).toLowerCase()], sessionId: '', range, namespace: '', agent: '' })
export const runsScope = (ids, range = DEFAULT_RANGE) => {
  const l = [...new Set((ids || []).map(s => String(s).toLowerCase()).filter(isId))].slice(0, MAX_SELECTED_RUNS)
  return l.length === 1 ? runScope(l[0], range) : { kind: l.length ? 'runs' : 'overall', runId: '', runIds: l, sessionId: '', range, namespace: '', agent: '' }
}
export const overallScope = (range = DEFAULT_RANGE) => ({ kind: 'overall', runId: '', runIds: [], sessionId: '', range, namespace: '', agent: '' })
export const sessionScope = (id, range = DEFAULT_RANGE) => (isSessionId(id) ? { ...overallScope(range), kind: 'session', sessionId: String(id) } : overallScope(range))
export const agentScope = (agent, range = DEFAULT_RANGE) => ({ ...overallScope(range), kind: agent ? 'agent' : 'overall', agent: agent || '' })

/** One click wider: any narrowed scope goes to Overall, keeping the time range. */
export const widen = scope => overallScope(scope && scope.range)
export const isNarrow = scope => !!scope && scope.kind !== 'overall'
export const isRunScoped = scope => !!scope && (scope.kind === 'run' || scope.kind === 'runs')
export const isSessionScoped = scope => !!scope && scope.kind === 'session'
/** Run and session scopes read the runs' whole life: the time range does not apply to them. */
export const isLifetimeScoped = scope => isRunScoped(scope) || isSessionScoped(scope)

/** Add or remove a run from a selection (a cell click in a heatmap, a node click in the topology). */
export function toggleRun(scope, id) {
  const cur = isRunScoped(scope) ? scope.runIds : []
  const i = String(id).toLowerCase()
  return runsScope(cur.includes(i) ? cur.filter(x => x !== i) : [...cur, i], scope && scope.range)
}

const short = id => String(id).slice(0, 8)
/** Breadcrumb trail: [{label, scope|null}]. The last item is the current scope (no link). */
export function crumbs(scope, { runName, sessionName } = {}) {
  const s = scope || overallScope()
  const all = { label: `Overall (${rangeOf(s.range).label})`, scope: widen(s) }
  if (s.kind === 'overall') return [{ label: all.label, scope: null }]
  const tail = s.kind === 'run' ? `Run ${runName || short(s.runId)}`
    : s.kind === 'runs' ? `${s.runIds.length} selected runs`
      : s.kind === 'session' ? `Session ID ${sessionName || short(s.sessionId)}`
        : s.kind === 'namespace' ? `Namespace ${s.namespace}` : `Agent ${s.agent}`
  return [all, { label: tail, scope: null }]
}

/** The sentence a view states about what it covers. */
export function scopeSummary(scope) {
  const s = scope || overallScope()
  const r = rangeOf(s.range).label
  switch (s.kind) {
    case 'run': return 'This run only.'
    case 'runs': return `${s.runIds.length} selected run${s.runIds.length === 1 ? '' : 's'}.`
    case 'session': return 'Every run with this Session ID, over its whole life.'
    case 'namespace': return `Runs of namespace ${s.namespace}, last ${r}.`
    case 'agent': return `Runs of agent ${s.agent}, last ${r}.`
    default: return `All runs, last ${r}.`
  }
}

/** Which scope kinds a view can honour. A view lists what it supports; others are not offered. */
/* To offer the session scope on a view, add 'session' to its list here and give the page the session reads
   (docs/handoff/c3-ui-compression-scope/shared-scope.md). */
const VIEWS = {
  default: ['run', 'runs', 'overall'],
  compression: ['run', 'runs', 'session', 'overall'],
  security: ['run', 'runs', 'session', 'overall'],
  guard: ['run', 'runs', 'session', 'overall'],
  alerts: ['run', 'runs', 'session', 'overall'],
  anomalies: ['run', 'runs', 'session', 'overall'],
  rogue: ['run', 'runs', 'session', 'overall'],
  evaluation: ['run', 'runs', 'session', 'overall'],
  quality: ['run', 'runs', 'session', 'overall'],
  reliability: ['run', 'runs', 'session', 'overall'],
  insights: ['run', 'runs', 'session', 'overall'],
  contextanalytics: ['run', 'runs', 'session', 'overall'],
  overview: ['run', 'runs', 'session', 'overall'],
  finsecops: ['run', 'runs', 'session', 'overall'],
  budget: ['run', 'runs', 'session', 'overall'],
  compliance: ['run', 'runs', 'session', 'overall'],
  topology: ['run', 'runs', 'overall', 'agent'],
  heatmap: ['run', 'runs', 'overall', 'agent'],
  lineage: ['run', 'runs', 'session', 'overall'],
  tooldecisions: ['run', 'runs', 'session', 'overall'],
  attachments: ['run', 'runs', 'session', 'overall'],
  datahandled: ['overall'],
  toolgraph: ['run'],
}
export const supports = (view, kind) => ((VIEWS[view] || VIEWS.default).includes(kind))

/** The honest reason a scope kind is not offered. */
export const NOT_AVAILABLE = {
  namespace: 'No data available: runs carry no namespace, so a view cannot be narrowed to one.',
  agent: 'No data available: this view has no per-agent figures.',
  runs: 'No data available: this view reads one run at a time.',
  session: 'No data available: this view cannot be narrowed to a Session ID.',
  range: 'No data available: this view always covers the last 24 hours.',
}

/** Sampling note for an overall view that read only some runs: counts always stated. */
export function sampleNote(read, total, noun = 'delegating runs', rule = 'with the most subagents') {
  const t = Number(total) || 0; const r = Math.min(Number(read) || 0, t)
  if (!t) return ''
  if (r >= t) return `All ${t} ${noun} in range were read.`
  return `Showing the ${r} ${noun} ${rule} of ${t} in range.`
}

/** Days to ask GET /api/data-handled for a range (it takes whole days, 1 to 30). */
export const rangeDays = id => Math.max(1, Math.min(30, Math.round(rangeHours(id) / 24)))
