// Turns view extras (wireframe RunTurns): Secured / Normal / Debug, 'N shown of M', calls inside a turn, per-call detail
// links, row actions and the suggested next step. Pure; nothing here invents a figure the payload does not carry.
const isNum = (v) => typeof v === 'number' && Number.isFinite(v)

export const TURN_VIEWS = [
  { id: 'secured', label: 'Secured', desc: 'Secured: metadata only, no content visible.' },
  { id: 'normal', label: 'Normal', desc: 'Normal: standard view.' },
  { id: 'debug', label: 'Debug', desc: 'Debug: full raw data and diagnostics (raw ids).' },
]
export const cleanTurnView = (v) => (TURN_VIEWS.some((x) => x.id === v) ? v : 'normal')

/** What a view shows. A turn title is the prompt preview (content), so Secured hides it; Debug adds raw ids. */
export function turnViewFlags(view) {
  const v = cleanTurnView(view)
  return { view: v, showTitle: v !== 'secured', showIds: v === 'debug', desc: TURN_VIEWS.find((x) => x.id === v).desc }
}

/** "12 shown of 111", or "111 shown" when everything is shown. */
export function shownOfText(shown, total) {
  const s = Math.min(shown, total)
  return s >= total ? `${total} shown` : `${s} shown of ${total}`
}

const SORT_LABEL = { seq: 'Turn', agent: 'Agent', cost: 'Cost', tokens: 'Tokens', latency: 'Latency', quality: 'Quality', warnings: 'Guard' }
/** "Sorted by Cost (descending). Click a column title to sort." */
export const sortSentence = (key, dir) => `Sorted by ${SORT_LABEL[key] || key} (${dir === 'asc' ? 'ascending' : 'descending'}). Click a column title to sort.`

const STATUS = {
  ok: { status: 'OK', tone: 'ok' }, blocked: { status: 'BLOCKED', tone: 'bad' }, error: { status: 'ERROR', tone: 'bad' },
  warn: { status: 'WARN', tone: 'warn' }, retry: { status: 'RETRY', tone: 'warn' }, open: { status: 'OPEN', tone: 'warn' },
  unknown: { status: 'UNKNOWN', tone: 'none' },
}

/** Calls of one turn row: its LLM requests (from /requests) and the tool / subagent calls the timeline recorded for the turn,
    in time order. -> [{key, kind: 'llm'|'tool'|'agent', status, tone, what, cost: number|null, ms: number|null, requestId}].
    There is no per-call quality field: it is not recorded (capture item rt-quality). */
export function callsOfTurn(row) {
  const out = []
  for (const r of row && Array.isArray(row.reqs) ? row.reqs : []) {
    const st = r.blocked ? 'blocked' : r.error ? 'error' : r.retry ? 'retry' : r.warned ? 'warn' : 'ok'
    out.push({ key: `r-${r.request_id}`, kind: 'llm', ...STATUS[st],
      what: `LLM call · ${String(r.model || 'model').replace('claude-', '')}${r.miss ? ' · cache miss' : ''}`,
      cost: isNum(r.cost_usd) ? r.cost_usd : null, ms: isNum(r.latency_ms) ? r.latency_ms : null, requestId: r.request_id || null,
      t: Date.parse(r.created_at || '') || 0 })
  }
  let i = 0
  for (const e of row && Array.isArray(row.events) ? row.events : []) {
    if (!e || (e.kind !== 'tool' && e.kind !== 'agent')) continue
    out.push({ key: `e-${e.span_id || `x${i++}`}`, kind: e.kind, ...(STATUS[e.status] || STATUS.unknown),
      what: `${e.kind === 'agent' ? 'Subagent call' : 'Tool call'} · ${e.name || e.kind}`,
      cost: null, ms: isNum(e.duration_ms) ? e.duration_ms : null, requestId: null, t: Date.parse(e.time || '') || 0 })
  }
  return out.sort((a, b) => a.t - b.t)
}

/** The seven per-call detail tabs of the wireframe, each pointing at the page that already shows it. `urlOf` is runTabUrl.
    `to` is null, with a reason, where there is no per-call view (tool calls have no request; Compliance has none yet). */
export function callTabLinks(runId, turnSeq, requestId, urlOf, { secured = false } = {}) {
  const has = !!requestId
  const trace = has ? urlOf(runId, 'trace', { turn: turnSeq || '', request: requestId }) : null
  const need = 'Pick an LLM call of this turn: tool calls have no per-call tabs'
  return [
    secured ? { label: 'Input / Output', to: null, reason: 'Content is hidden in Secured view: sizes and hashes only', note: '' }
      : { label: 'Input / Output', to: trace, reason: has ? '' : need, note: 'Execution Trace tab: the request and what each component did to it' },
    { label: 'AQ Pipeline', to: trace, reason: has ? '' : need, note: 'Execution Trace tab: compression, guard and cache steps of this call' },
    { label: 'Context', to: urlOf(runId, 'context'), reason: '', note: 'Context tab: window fill and the latest prompt (it opens the latest call, not this one)' },
    { label: 'Security', to: urlOf(runId, 'warnings'), reason: '', note: 'Safety tab: secrets, personal data and the rules that fired' },
    { label: 'Quality', to: urlOf(runId, 'quality'), reason: '', note: 'Quality tab: prompt scores (response quality is not recorded yet)' },
    { label: 'Compliance', to: null, reason: 'There is no per-call compliance view yet', note: '' },
    { label: 'Meta', to: trace, reason: has ? '' : need, note: 'Execution Trace tab: ids and timings of the request' },
  ]
}

/** The suggested next step (wireframe rule): LOW-Q -> test a fix; blocked or errored -> open the turn; warned -> mark expected;
    otherwise compare with the previous turn when there is one. A step the console cannot do yet falls back to 'open'. */
export function nextStep(row, { hasPrev = false, canTestFix = false, canMarkExpected = false } = {}) {
  let id = 'open'
  if (row.quality !== null && row.quality !== undefined && row.quality < 0.5) id = 'fix'
  else if (row.blocked || row.errors) id = 'open'
  else if (row.warned) id = 'expected'
  else if (hasPrev) id = 'compare'
  if (id === 'fix' && !canTestFix) id = 'open'
  if (id === 'expected' && !canMarkExpected) id = 'open'
  return id
}

export const NEXT_LABEL = { open: 'Open turn', compare: 'Compare with previous turn', fix: 'Test a fix', expected: 'Mark expected', replay: 'Replay with another model' }

/** Row actions. Open turn and Replay are links, Compare toggles the inline comparison, Test a fix and Mark expected have no
    endpoint yet so they are listed disabled with the reason. `caps` turns a capability on when its endpoint exists.
    -> [{id, label, kind: 'link'|'toggle'|'disabled', to, reason, primary}] */
export function turnActions(row, { runId, hasPrev, urlOf, caps = {} }) {
  const open = row.firstRequestId ? urlOf(runId, 'trace', { turn: row.seq || '', request: row.firstRequestId }) : null
  const next = nextStep(row, { hasPrev, canTestFix: !!caps.testFix, canMarkExpected: !!caps.markExpected })
  const list = [
    open ? { id: 'open', kind: 'link', to: open } : { id: 'open', kind: 'disabled', reason: 'No request recorded for this turn' },
    hasPrev ? { id: 'compare', kind: 'toggle' } : { id: 'compare', kind: 'disabled', reason: 'This is the first turn in the list' },
    caps.testFix ? { id: 'fix', kind: 'toggle' } : { id: 'fix', kind: 'disabled', capture: 'rt-test-fix', reason: 'No endpoint creates an A/B test from a turn yet' },
    { id: 'replay', kind: 'link', to: `/runs/${runId}/replay?turn=${row.seq}` },
    caps.markExpected ? { id: 'expected', kind: 'toggle' } : { id: 'expected', kind: 'disabled', capture: 'rt-mark-expected', reason: 'No endpoint stores an expected pattern yet' },
  ]
  return list.map((a) => ({ ...a, label: NEXT_LABEL[a.id], primary: a.id === next }))
}

/** Held requests per turn from the live /v1/debug/paused list, limited to the run ids of this run family: Map(turn -> count). */
export function heldByTurn(paused, runIds) {
  const ids = runIds instanceof Set ? runIds : new Set(runIds || [])
  const out = new Map()
  for (const h of Array.isArray(paused) ? paused : []) {
    if (!h || typeof h !== 'object' || !ids.has(h.run_id)) continue
    const t = isNum(h.turn) ? h.turn : 0
    out.set(t, (out.get(t) || 0) + 1)
  }
  return out
}

/** Held column text: 'H held' while the live list holds a request of the turn; 'H held earlier' if a requests row says so. */
export function heldText(row, heldNow) {
  if (heldNow > 0) return `H held${heldNow > 1 ? ` x${heldNow}` : ''}`
  return row && row.held ? 'H held earlier' : ''
}

/** Legend lines under the table (wireframe wording). */
export const TURN_LEGEND = [
  'Q column: plain = 0.80 or more · down arrow = under 0.80 · "!" and LOW-Q = under 0.50.',
  'Eval column: det = deterministic rules (exact), judge = model judge (estimate).',
  'H = request held by debug mode.',
]

/** "Main agent, Oct 29, 08:00 to 12:00" from an agent label and from/to (ms). */
export function filterBannerText(agentLabel, from, to, locale = 'en-US') {
  const day = (t) => t.toLocaleString(locale, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })
  const hm = (t) => t.toLocaleTimeString(locale, { hour: '2-digit', minute: '2-digit', hour12: false })
  const who = agentLabel || 'All agents'
  if (from === null || from === undefined) return who
  const a = new Date(from)
  if (to === null || to === undefined) return `${who}, ${day(a)} to now`
  const b = new Date(to)
  return `${who}, ${day(a)} to ${a.toDateString() === b.toDateString() ? hm(b) : day(b)}`
}

/** P50 and P95 of the latencies (ms) of a turn's requests, nearest-rank; null when none recorded. */
export function latencyPcts(row) {
  const v = (row && Array.isArray(row.reqs) ? row.reqs : []).map((r) => r.latency_ms).filter(isNum).sort((a, b) => a - b)
  if (!v.length) return null
  const at = (p) => v[Math.min(v.length - 1, Math.max(0, Math.ceil(p * v.length) - 1))]
  return { p50: at(0.5), p95: at(0.95), n: v.length }
}
