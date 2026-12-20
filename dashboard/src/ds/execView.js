/* Execution tree view model (pure, no React): the words, tones and shapes for GET /api/runs/{id}/execution
   (schema cc/exec-tree/v1). Figures are the server's; this file only shapes and words them. Honesty rules:
   - a recovered failure stays visible under a node that finally succeeded (attempts are never collapsed away);
   - denied (policy said no), failed (it ran and broke) and rejected (an approver said no) are three different words;
   - partial coverage is never worded as complete; an unknown cost is "unknown", never $0;
   - a team is structure (it groups agents, does no work itself) and is worded differently from an agent. */

export const SCHEMA = 'cc/exec-tree/v1'
/** The basis word of a node built from proxy facts, and the banner of a view built only from them. */
export const PROXY_BASIS = 'Seen by the proxy'
export const PROXY_BANNER = 'Partial view from the proxy: it sees requests, sub-runs and recorded tool calls, not teams, approvals or retries.'
export const isProxyView = data => !!data && data.source === 'proxy'
/** The banner text of a proxy view ('' for any other): the fixed sentence plus what the server lists as not observed. */
export function proxyBanner(data) {
  if (!isProxyView(data)) return ''
  const no = arr(data.not_observed).map(x => String(x).replace(/_/g, ' '))
  return no.length ? `${PROXY_BANNER} Not observed: ${no.join(', ')}.` : PROXY_BANNER
}
export const UNKNOWN = 'unknown'
const isNum = v => typeof v === 'number' && Number.isFinite(v)
const arr = x => (Array.isArray(x) ? x : [])

export const TYPES = ['workflow', 'team', 'agent', 'model_call', 'tool', 'approval', 'custom']
export const STATUSES = ['incomplete', 'running', 'waiting', 'succeeded', 'failed', 'cancelled', 'timed_out', 'denied', 'rejected', 'paused_resumed']

const TYPE_LABEL = {
  workflow: 'Workflow', team: 'Team (structure)', agent: 'Agent', model_call: 'Model call',
  tool: 'Tool call', approval: 'Approval', custom: 'Custom step',
}
export const typeLabel = t => TYPE_LABEL[t] || (t ? String(t) : 'Step')
/** A team groups agents; it is not an actor and has no calls of its own. */
export const isStructural = node => !!node && node.type === 'team'

const STATUS = {
  incomplete: ['Incomplete (no end recorded)', 'warn'],
  running: ['Running', 'info'],
  waiting: ['Waiting', 'info'],
  succeeded: ['Succeeded', 'ok'],
  failed: ['Failed', 'bad'],
  cancelled: ['Cancelled', 'plain'],
  timed_out: ['Timed out', 'bad'],
  denied: ['Denied by policy (not run)', 'warn'],
  rejected: ['Rejected by approver (not run)', 'warn'],
  resumed: ['Resumed', 'plain'],
  paused_resumed: ['Paused for approval, then resumed (continued in the segment that answered it)', 'plain'],
}
export const statusLabel = s => (STATUS[s] ? STATUS[s][0] : s ? String(s) : 'Status not recorded')
export const statusTone = s => (STATUS[s] ? STATUS[s][1] : 'plain')

/** What the application reported a node ended as (an explicit lifecycle fact, never inferred from approvals): '' when
 * it reported nothing. The node's own status stays the lifecycle fact; this is worded next to it. */
export const hasOutcome = node => !!node && node.type !== 'approval' && node.outcome === 'rejected'
export const outcomeText = node => (hasOutcome(node) ? 'Stopped: rejected (reported by the application)' : '')
/** The word and tone a node shows: its reported outcome when it has one, else its status. */
export const nodeStatusText = node => (hasOutcome(node) ? outcomeText(node) : statusLabel(node && node.status))
export const nodeStatusTone = node => (hasOutcome(node) ? 'warn' : statusTone(node && node.status))

/** The approval decision of a node: the server's `decision` (requested|approved|rejected|expired|none) kept apart from its
 * last phase (`resumed`). An older server without the field falls back to the status. */
export function approvalDecision(node) {
  const n = node || {}
  if (typeof n.decision === 'string') return n.decision
  if (n.status === 'rejected') return 'rejected'
  if (n.status === 'succeeded' || n.status === 'approved') return 'approved'
  if (n.status === 'expired') return 'expired'
  if (n.status === 'waiting') return 'requested'
  return 'none'
}
const wasResumed = n => n.resumed === true || arr(n.approvals).some(a => a && a.phase === 'resumed') || n.status === 'resumed'
/** An approval node's word: a rejection is shown as a rejection (also after the run resumed), never as a success;
 * "Approved" only when approved; resumption is stated separately. */
export function approvalText(node) {
  const n = node || {}
  const unverified = arr(n.approvals).some(a => a && a.decision_verified === false)
  const d = approvalDecision(n)
  let base
  if (n.status === 'denied') base = 'Denied by policy'
  else if (d === 'rejected') base = 'Rejected by approver'
  else if (d === 'approved') base = 'Approved'
  else if (d === 'expired') base = 'Expired without a decision'
  else if (d === 'requested') base = 'Waiting for approval'
  else base = statusLabel(n.status)
  if (wasResumed(n) && ['rejected', 'approved', 'expired'].includes(d)) base += ', then resumed'
  return unverified ? `${base} (decision not verified)` : base
}
export function approvalTone(node) {
  const n = node || {}
  if (n.status === 'denied') return 'warn'
  return { rejected: 'warn', expired: 'warn', approved: 'ok', requested: 'info' }[approvalDecision(n)] || statusTone(n.status)
}

const isFailedAttempt = a => !!a && (!!a.error_class || a.phase === 'failed' || a.phase === 'error')
export function failedAttempts(node) { return arr(node && node.attempts).filter(isFailedAttempt) }
export function retryCount(node) { return Math.max(0, arr(node && node.attempts).length - 1) }
/** Words for a node's retry/recovery state; '' when nothing to say. A recovered failure is always named. */
export function recoveryText(node) {
  const n = node || {}
  const f = failedAttempts(n).length
  const r = retryCount(n)
  if (n.recovered_failure) {
    const k = f || r || 1
    return `Recovered after ${k} failed attempt${k === 1 ? '' : 's'}; final result ${statusLabel(n.status).toLowerCase()}`
  }
  if (r > 0) return `${r} retr${r === 1 ? 'y' : 'ies'}`
  return ''
}

export function fmtMs(ms) {
  if (!isNum(ms)) return UNKNOWN
  if (ms < 1000) return `${Math.round(ms)} ms`
  if (ms < 60000) return `${(ms / 1000).toFixed(1)} s`
  return `${Math.floor(ms / 60000)}m ${Math.round((ms % 60000) / 1000)}s`
}

/** One attempt's line: 'Attempt 2 (model retry: rate_limit), rate_limit, backoff 500 ms, 1.2 s'; not executed is said. */
export function attemptText(a) {
  const x = a || {}
  const parts = [`Attempt ${isNum(x.attempt) ? x.attempt : '?'}`]
  if (x.retry_layer) parts[0] += ` (${x.retry_layer} retry${x.retry_reason ? `: ${x.retry_reason}` : ''})`
  if (x.error_class) parts.push(String(x.error_class))
  if (isNum(x.backoff_ms) && x.backoff_ms > 0) parts.push(`backoff ${fmtMs(x.backoff_ms)}`)
  parts.push(isNum(x.duration_ms) ? fmtMs(x.duration_ms) : 'duration not recorded')
  if (x.executed === false) parts.push('not executed')
  return parts.join(', ')
}

function usd(v) { return v > 0 && v < 0.01 ? '<$0.01' : `$${v.toFixed(2)}` }
export const COST_BASIS = {
  measured: 'measured', inferred: 'inferred from tokens and the price table', partial: 'partial: some calls have no cost', unknown: 'cost not recorded',
  none: 'no model calls',
}
/** Cost words from a usage object and its basis. Unknown/absent cost is "cost unknown", never $0; inferred is "~"; partial is a floor. */
export function costText(usage, basis) {
  const u = usage || {}
  const c = isNum(u.cost_usd) ? u.cost_usd : isNum(u.cost) ? u.cost : null
  if (basis === 'none' && c === null) return 'no model calls'
  if (c === null || basis === 'unknown' || !COST_BASIS[basis]) return 'cost unknown'
  if (basis === 'partial') return `at least ${usd(c)} (partial)`
  if (basis === 'inferred') return `~${usd(c)} (inferred)`
  return usd(c)
}
export function tokensText(usage) {
  const u = usage || {}
  const i = isNum(u.input_tokens) ? u.input_tokens : null
  const o = isNum(u.output_tokens) ? u.output_tokens : null
  if (i === null && o === null) return 'tokens unknown'
  return `${i === null ? '?' : i} in / ${o === null ? '?' : o} out`
}
export const costBasisLabel = b => COST_BASIS[b] || COST_BASIS.unknown

/** Coverage -> {complete, tone, text}. Complete only when every node has a terminal and nothing is orphaned, missing a parent or refused. */
export function coverageInfo(cov) {
  if (!cov || !isNum(cov.nodes)) return { complete: false, tone: 'warn', text: 'Coverage not reported: treat this tree as partial.' }
  // a view built from proxy facts is partial by construction (the proxy never sees ends, teams, approvals or retries)
  if (typeof cov.partial_reason === 'string' && cov.partial_reason) return { complete: false, tone: 'warn', text: cov.partial_reason }
  const gaps = []
  if (!isNum(cov.with_terminal)) gaps.push('end state not reported')
  else {
    const waiting = isNum(cov.waiting) ? Math.max(0, cov.waiting) : 0
    const noEnd = cov.nodes - cov.with_terminal - waiting
    if (waiting > 0) gaps.push(`${waiting} still waiting for approval`)
    if (noEnd > 0) gaps.push(`${noEnd} of ${cov.nodes} node${cov.nodes === 1 ? '' : 's'} have no recorded end`)
  }
  if (cov.orphans > 0) gaps.push(`${cov.orphans} orphan${cov.orphans === 1 ? '' : 's'}`)
  if (cov.missing_parent > 0) gaps.push(`${cov.missing_parent} with a parent that was never seen`)
  if (cov.cycle_refused > 0) gaps.push(`${cov.cycle_refused} link${cov.cycle_refused === 1 ? '' : 's'} refused (would form a cycle)`)
  const resumed = isNum(cov.resumed) ? Math.max(0, cov.resumed) : 0
  const cont = resumed > 0 ? ` ${resumed} paused segment${resumed === 1 ? ' was' : 's were'} resumed after approval and continued in the segment that answered it.` : ''
  if (!gaps.length) return { complete: true, tone: 'ok', text: `Complete: all ${cov.nodes} node${cov.nodes === 1 ? '' : 's'} have a recorded end.${cont}` }
  return { complete: false, tone: 'warn', text: `Partial: ${gaps.join('; ')}.${cont} Figures below cover only what was recorded.` }
}

const SEV = { failed: 0, timed_out: 0, denied: 1, rejected: 1, incomplete: 2, waiting: 3, running: 3, cancelled: 4, paused_resumed: 5, succeeded: 5 }
const total = n => arr(n.attempts).reduce((s, a) => s + (a && isNum(a.duration_ms) ? a.duration_ms : 0), 0)
const SORTS = {
  order: () => 0,
  status: (a, b) => (SEV[a.status] ?? 6) - (SEV[b.status] ?? 6),
  duration: (a, b) => total(b) - total(a),
}
export const SORT_OPTIONS = [['order', 'Recorded order'], ['status', 'Problems first'], ['duration', 'Slowest first']]

/** Nodes -> forest of {node, children, depth, root_reason}. A node whose parent is missing becomes a root flagged
 *  'missing_parent'; a parent cycle is cut ('cycle'), never looped. Server order is kept unless `sort` says otherwise. */
export function buildTree(nodes, { sort = 'order' } = {}) {
  const list = arr(nodes).filter(n => n && n.exec_id !== undefined && n.exec_id !== null)
  const byId = new Map(list.map(n => [n.exec_id, n]))
  const kids = new Map()
  const roots = []
  const reason = new Map()
  const cyclic = id => {
    const seen = new Set([id])
    let p = byId.get(id).parent
    while (p !== undefined && p !== null && byId.has(p)) { if (seen.has(p)) return true; seen.add(p); p = byId.get(p).parent }
    return false
  }
  for (const n of list) {
    const p = n.parent
    if (p === undefined || p === null || p === '') roots.push(n)
    else if (!byId.has(p)) { roots.push(n); reason.set(n.exec_id, 'missing_parent') }
    else if (cyclic(n.exec_id)) { roots.push(n); reason.set(n.exec_id, 'cycle') }
    else { if (!kids.has(p)) kids.set(p, []); kids.get(p).push(n) }
  }
  const cmp = SORTS[sort] || SORTS.order
  const make = (n, depth) => ({ node: n, depth, root_reason: reason.get(n.exec_id) || '', children: arr(kids.get(n.exec_id)).slice().sort(cmp).map(c => make(c, depth + 1)) })
  return roots.slice().sort(cmp).map(n => make(n, 0))
}

/** Depth-first flat rows of a forest. Collapsed ids hide their descendants. */
export function flatten(forest, collapsed = new Set()) {
  const out = []
  const walk = t => { out.push(t); if (!collapsed.has(t.node.exec_id)) t.children.forEach(walk) }
  arr(forest).forEach(walk)
  return out
}

/* ---- filters: fixed sets, so the page renders selects ---- */
export const FILTER_OPTIONS = {
  type: [['', 'Any type'], ...TYPES.map(t => [t, typeLabel(t)])],
  status: [['', 'Any status'], ...STATUSES.map(s => [s, statusLabel(s)])],
  retries: [['', 'Any'], ['yes', 'Retried'], ['recovered', 'Recovered after a failure']],
  approval: [['', 'Any'], ['approved', 'Approved'], ['rejected', 'Rejected'], ['denied', 'Denied by policy'], ['waiting', 'Waiting']],
}
export const EMPTY_FILTERS = { type: '', status: '', tool: '', retries: '', approval: '' }

/** Query string for the server (only set filters, only fixed-set values accepted). */
export function filterQuery(f) {
  const x = { ...EMPTY_FILTERS, ...(f || {}) }
  const p = new URLSearchParams()
  for (const k of ['type', 'status', 'retries', 'approval']) if (x[k] && FILTER_OPTIONS[k].some(o => o[0] === x[k])) p.set(k, x[k])
  if (x.tool) p.set('tool', x.tool)
  const s = p.toString()
  return s ? `?${s}` : ''
}
export const filtersActive = f => filterQuery(f) !== ''

/** Does one node match the filters (client side, for the loaded page)? */
export function matches(node, f) {
  const x = { ...EMPTY_FILTERS, ...(f || {}) }
  const n = node || {}
  if (x.type && n.type !== x.type) return false
  if (x.status && n.status !== x.status) return false
  if (x.tool && !(n.type === 'tool' && String(n.label || '') === x.tool)) return false
  if (x.retries === 'yes' && retryCount(n) < 1) return false
  if (x.retries === 'recovered' && !n.recovered_failure) return false
  if (x.approval) {
    // a workflow / agent segment that is still paused matches `waiting` (its approval has no answer); a continued one does not
    if (n.type !== 'approval') return x.approval === 'waiting' && n.status === 'waiting' && !n.terminal
    if (x.approval === 'denied') { if (n.status !== 'denied') return false } else if (approvalDecision(n) !== ({ approved: 'approved', rejected: 'rejected', waiting: 'requested' }[x.approval])) return false
  }
  return true
}

/** Matching nodes plus their ancestors (kept as context). Returns {nodes, match: Set of matching exec_id}. */
export function filterNodes(nodes, f) {
  const list = arr(nodes)
  if (!filtersActive(f)) return { nodes: list, match: new Set(list.map(n => n.exec_id)) }
  const byId = new Map(list.map(n => [n.exec_id, n]))
  const match = new Set(list.filter(n => matches(n, f)).map(n => n.exec_id))
  const keep = new Set(match)
  for (const id of match) {
    let p = byId.get(id).parent
    const seen = new Set()
    while (p !== undefined && p !== null && byId.has(p) && !seen.has(p)) { keep.add(p); seen.add(p); p = byId.get(p).parent }
  }
  return { nodes: list.filter(n => keep.has(n.exec_id)), match }
}

/** Distinct tool names in the nodes (the options of the tool select). */
export function toolNames(nodes) {
  return [...new Set(arr(nodes).filter(n => n && n.type === 'tool' && n.label).map(n => String(n.label)))].sort()
}

/** Timeline rows: one per attempt, in tree order, with a bar width relative to the longest attempt.
 *  A node with no attempts still gets one row (no duration recorded) so it is not silently missing. */
export function timelineRows(forest) {
  const rows = []
  let max = 0
  for (const t of flatten(forest)) {
    const n = t.node
    const at = arr(n.attempts)
    const base = { exec_id: n.exec_id, depth: t.depth, label: n.label || String(n.exec_id), type: n.type, status: n.status }
    if (!at.length) { rows.push({ ...base, key: `${n.exec_id}#0`, attempt: null, text: 'no attempts recorded', duration_ms: null, failed: false, retry: false, op_id: '' }); continue }
    at.forEach((a, i) => {
      const d = isNum(a.duration_ms) ? a.duration_ms : null
      if (d !== null && d > max) max = d
      rows.push({ ...base, key: `${n.exec_id}#${i}`, attempt: a.attempt, text: attemptText(a), duration_ms: d, failed: isFailedAttempt(a), retry: !!a.retry_layer, op_id: a.op_id || '' })
    })
  }
  return rows.map(r => ({ ...r, pct: r.duration_ms !== null && max > 0 ? Math.max(2, Math.round((r.duration_ms / max) * 100)) : 0 }))
}

/** One node's detail lines (drill-down for agent, tool attempt, model call). */
export function nodeDetail(node, nodes) {
  const n = node || {}
  return {
    title: n.label || String(n.exec_id || 'Step'),
    type: typeLabel(n.type),
    structural: isStructural(n),
    status: nodeStatusText(n),
    tone: n.type === 'approval' ? approvalTone(n) : nodeStatusTone(n),
    outcome: outcomeText(n),
    basis: n.basis === 'explicit' ? 'Reported by the application through the lifecycle API' : n.basis === 'observed' ? 'Observed by a framework hook' : n.basis === 'proxy' ? PROXY_BASIS : 'Basis not recorded',
    recovery: recoveryText(n),
    approval: n.type === 'approval' ? approvalText(n) : '',
    attempts: arr(n.attempts).map(a => ({ ...a, text: attemptText(a), failed: isFailedAttempt(a) })),
    own: `${costText(n.self_usage, n.cost_basis)} · ${tokensText(n.self_usage)}`,
    rollup: `${costText(n.rollup_usage, n.cost_basis)} · ${tokensText(n.rollup_usage)}`,
    costBasis: costBasisLabel(n.cost_basis),
    childCount: arr(nodes).filter(c => c && c.parent === n.exec_id).length,
    structuralNote: isStructural(n) ? 'A team is structure: it groups agents and makes no calls of its own. Its figures are the sum of its members.' : '',
  }
}

/** The headline for the page: what ran, what went wrong, how complete. {text, tone, basis} for PageStory. */
export function execStory(data) {
  if (!data || !Array.isArray(data.nodes)) return null
  const ns = data.nodes
  const cov = coverageInfo(data.coverage)
  const bad = ns.filter(n => ['failed', 'timed_out'].includes(n.status)).length
  const refused = ns.filter(n => ['denied', 'rejected'].includes(n.status)).length
  const rec = ns.filter(n => n.recovered_failure).length
  const bits = [`${ns.length} step${ns.length === 1 ? '' : 's'}`]
  if (bad) bits.push(`${bad} failed`)
  if (refused) bits.push(`${refused} refused`)
  if (rec) bits.push(`${rec} recovered after a failure`)
  const stopped = ns.filter(hasOutcome).length
  if (stopped) bits.push(`${stopped} stopped by a rejection (reported by the application)`)
  const rej = ns.filter(n => n.type === 'approval' && approvalDecision(n) === 'rejected').length
  if (rej) bits.push(`${rej} approval${rej === 1 ? '' : 's'} rejected`)
  return { text: `${bits.join(', ')}${cov.complete ? '' : ' (partial)'}.`, tone: bad ? 'bad' : (refused || rec || stopped || !cov.complete) ? 'warn' : 'ok', basis: cov.complete ? 'measured' : 'partial' }
}
