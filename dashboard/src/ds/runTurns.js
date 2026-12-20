// Run page Turns view: one row per turn built from /api/runs/{id}/requests (tokens, cost, latency, guard flags) and
// /api/runs/{id}/timeline (titles, prompt kind). Pure helpers; no field is invented: a quality score the payload does
// not carry is 'not scored', a latency it does not carry is null.
export const TURN_PAGE = 100
const MACHINE_KINDS = new Set(['agent_message', 'continued', 'notification', 'command_output', 'hook', 'nudge', 'subagent'])
const n = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : 0)
const isNum = (v) => typeof v === 'number' && Number.isFinite(v)

/** 'human' | 'agent' | 'unclassified' (no prompt kind recorded for the turn) | 'setup' (turn 0, before the first prompt). */
export function turnKind(promptKind, seq) {
  if (!n(seq)) return 'setup'
  if (promptKind === 'human') return 'human'
  if (MACHINE_KINDS.has(promptKind)) return 'agent'
  return 'unclassified'
}
export const TURN_KIND_LABEL = { human: 'Human', agent: 'Agent', unclassified: 'Not classified', setup: 'Before first turn' }

/** Quality text for a score: never colour-only. {text, tone: 'none'|'ok'|'low'|'warn', flag}. */
export function qualityMark(score) {
  if (!isNum(score)) return { text: 'not scored', tone: 'none', flag: '' }
  const t = score.toFixed(2)
  if (score < 0.5) return { text: `⚠ LOW-Q ${t}`, tone: 'low', flag: 'LOW-Q' }
  if (score < 0.8) return { text: `↓ Q:${t}`, tone: 'warn', flag: '' }
  return { text: `Q:${t}`, tone: 'ok', flag: '' }
}

/** Requests inside the filter: agent (run id), from/to (ms since epoch, to exclusive). */
export function filterRequests(requests, { agent = '', from = null, to = null } = {}) {
  return (Array.isArray(requests) ? requests : []).filter((r) => {
    if (!r || typeof r !== 'object') return false
    if (agent && r.run_id !== agent) return false
    if (from !== null || to !== null) {
      const t = Date.parse(r.created_at || '')
      if (isNaN(t)) return false
      if (from !== null && t < from) return false
      if (to !== null && t >= to) return false
    }
    return true
  })
}

/** Rows (newest turn first) for the requests, joined to the timeline's `turns` ([{turn_seq, title, prompt_kind, requests, cost_usd}]).
    `rootRunId` separates main-agent from subagent requests. With `filtered` the cost and request count are the
    listed requests' own; unfiltered they are the timeline's lifetime totals for the turn when it has them. */
export function buildTurnRows({ requests, turns, rootRunId, filtered = false }) {
  const meta = new Map((Array.isArray(turns) ? turns : []).map((t) => [n(t.turn_seq), t]))
  const by = new Map()
  for (const r of Array.isArray(requests) ? requests : []) {
    const seq = n(r.turn_seq)
    if (!by.has(seq)) by.set(seq, [])
    by.get(seq).push(r)
  }
  if (!filtered) for (const seq of meta.keys()) if (!by.has(seq)) by.set(seq, [])
  const rows = []
  for (const [seq, list] of by) {
    const m = meta.get(seq) || {}
    const sorted = [...list].sort((a, b) => Date.parse(a.created_at || '') - Date.parse(b.created_at || ''))
    const lat = sorted.map((r) => r.latency_ms).filter(isNum)
    const q = sorted.map((r) => r.quality_score).filter(isNum)
    const sub = new Set(sorted.filter((r) => r.run_id && r.run_id !== rootRunId).map((r) => r.run_id))
    const sumCost = sorted.reduce((s, r) => s + n(r.cost_usd), 0)
    const useTotals = !filtered && isNum(m.cost_usd)
    rows.push({
      seq,
      title: m.title || '',
      kind: turnKind(m.prompt_kind || '', seq),
      requests: useTotals && isNum(m.requests) ? m.requests : sorted.length,
      listed: sorted.length,
      subagents: sub.size,
      mainRequests: sorted.filter((r) => !r.run_id || r.run_id === rootRunId).length,
      models: [...new Set(sorted.map((r) => r.model).filter(Boolean))],
      cost: useTotals ? m.cost_usd : sumCost,
      costApprox: !!m.cost_approximate,
      tokensIn: sorted.reduce((s, r) => s + n(r.input_tokens) + n(r.cache_read_tokens) + n(r.cache_write_tokens), 0),
      tokensOut: sorted.reduce((s, r) => s + n(r.output_tokens), 0),
      latencyMs: lat.length ? Math.max(...lat) : null,
      warned: sorted.filter((r) => r.warned).length,
      blocked: sorted.filter((r) => r.blocked).length,
      errors: sorted.filter((r) => r.error).length,
      misses: sorted.filter((r) => r.miss).length,
      quality: q.length ? Math.min(...q) : null,
      startedAt: sorted.length ? sorted[0].created_at : (m.started_at || null),
      firstRequestId: sorted.length ? sorted[0].request_id : null,
      held: sorted.some((r) => r.held_by_debug === true),
      reqs: sorted,
      events: Array.isArray(m.events) ? m.events : [],
    })
  }
  return rows.sort((a, b) => b.seq - a.seq)
}

export const TURN_SORTS = [
  { id: 'seq', label: 'Turn' }, { id: 'agent', label: 'Agent' }, { id: 'cost', label: 'Cost' }, { id: 'tokens', label: 'Tokens' },
  { id: 'latency', label: 'Latency' }, { id: 'quality', label: 'Quality' }, { id: 'warnings', label: 'Guard' },
]
const SORT_VAL = {
  seq: (r) => r.seq, cost: (r) => r.cost, tokens: (r) => r.tokensIn + r.tokensOut,
  latency: (r) => r.latencyMs, warnings: (r) => r.warned + r.blocked * 100, quality: (r) => r.quality,
  agent: (r) => agentText(r).toLowerCase(),
}
/** Sorted copy; rows without the value (no latency, not scored) sort last in either direction. */
export function sortTurnRows(rows, key = 'seq', dir = 'desc') {
  const f = SORT_VAL[key] || SORT_VAL.seq
  const sign = dir === 'asc' ? 1 : -1
  return [...rows].sort((a, b) => {
    const x = f(a), y = f(b)
    if (x === null || x === undefined) return y === null || y === undefined ? 0 : 1
    if (y === null || y === undefined) return -1
    if (typeof x === 'string' || typeof y === 'string') return String(x).localeCompare(String(y)) * sign || b.seq - a.seq
    return (x - y) * sign || b.seq - a.seq
  })
}

/** Guard text for a row: 'clear' | 'warned 2' | 'blocked 1 · warned 2'. */
export function guardText(r) {
  const p = []
  if (r.blocked) p.push(`blocked ${r.blocked}`)
  if (r.warned) p.push(`warned ${r.warned}`)
  return p.length ? p.join(' · ') : 'clear'
}

/** Short label for who ran a turn. */
export function agentText(r) {
  if (r.subagents && r.mainRequests) return `main + ${r.subagents} subagent${r.subagents === 1 ? '' : 's'}`
  if (r.subagents) return `${r.subagents} subagent${r.subagents === 1 ? '' : 's'}`
  return r.listed ? 'main' : '-'
}

/** Comparison of a turn with the previous one: [{label, current, previous, delta}] with text values. `fmt` = {usd, tok, ms}. */
export function compareTurns(cur, prev, fmt) {
  if (!cur || !prev) return []
  const d = (a, b) => (isNum(a) && isNum(b) ? a - b : null)
  const sgn = (v, f) => (v === null ? 'needs data' : `${v > 0 ? '+' : v < 0 ? '-' : ''}${f(Math.abs(v))}`)
  const lat = (v) => (v === null ? 'needs data' : fmt.ms(v))
  return [
    { label: 'Cost', current: fmt.usd(cur.cost), previous: fmt.usd(prev.cost), delta: sgn(d(cur.cost, prev.cost), fmt.usd) },
    { label: 'Tokens in', current: fmt.tok(cur.tokensIn), previous: fmt.tok(prev.tokensIn), delta: sgn(d(cur.tokensIn, prev.tokensIn), fmt.tok) },
    { label: 'Tokens out', current: fmt.tok(cur.tokensOut), previous: fmt.tok(prev.tokensOut), delta: sgn(d(cur.tokensOut, prev.tokensOut), fmt.tok) },
    { label: 'Slowest request', current: lat(cur.latencyMs), previous: lat(prev.latencyMs), delta: sgn(d(cur.latencyMs, prev.latencyMs), fmt.ms) },
    { label: 'Requests', current: String(cur.requests), previous: String(prev.requests), delta: sgn(d(cur.requests, prev.requests), String) },
  ]
}

/** The previous turn (next lower turn number present) in `rows`, or null. */
export function previousTurn(rows, seq) {
  let best = null
  for (const r of rows) if (r.seq < seq && (best === null || r.seq > best.seq)) best = r
  return best
}

/** What the Turns tab's guide should say, from the rows. */
export function turnsGuide(rows) {
  const low = rows.filter((r) => r.quality !== null && r.quality < 0.5).length
  const blocked = rows.reduce((s, r) => s + r.blocked, 0)
  const errors = rows.reduce((s, r) => s + r.errors, 0)
  const parts = []
  if (blocked) parts.push(`${blocked} blocked request${blocked === 1 ? '' : 's'}`)
  if (errors) parts.push(`${errors} errored request${errors === 1 ? '' : 's'}`)
  if (low) parts.push(`${low} low-quality turn${low === 1 ? '' : 's'}`)
  return { healthy: !low && !blocked && !errors, summary: parts.join(', ') }
}

/** Filter params from a getter (name -> string|null): {agent, from, to}; anything invalid is dropped. */
export function turnFilter(get) {
  const a = get('agent') || ''
  const ms = (v) => (/^\d{10,14}$/.test(v || '') ? Number(v) : null)
  return { agent: /^[0-9a-f-]{36}$/i.test(a) ? a.toLowerCase() : '', from: ms(get('from')), to: ms(get('to')) }
}
export const hasFilter = (f) => !!(f.agent || f.from !== null || f.to !== null)
