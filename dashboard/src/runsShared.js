/* Pure helpers for the run-centric pages (no React): formatting, sorting, grouping, URLs, redirects.
   Tested with `npm test` (node --test). `num`/`arr` live in traceShared (one copy) and are re-exported. */
import { fmtMoney, fmtTime } from './ds/format.js'
import { errorWords } from './ds/errorWords.js'
import { num, arr } from './components/traceShared.js'
import { apiFetch } from './api.js'

export { num, arr }

// The run page's tab bar, in labelled groups (decisions 2026-11-29-nav-regroup-and-run-menu and the run-tab merge): the run itself, the four
// lenses (the same ones as the product areas, scoped to this one run) and the deep views. Three tabs hold two views each, switched
// inside the tab (RUN_TAB_VIEWS): Turns = Events | Table, Trace = Requests | Spans, Agents = List | Graph. `quality` is the old Prompt
// Quality tab, `warnings` the old Warnings & guard tab (now Safety). Every OLD ?tab= value still opens (RUN_TAB_ALIASES, resolveRunTab).
export const RUN_TAB_GROUPS = [
  { id: 'run', label: 'Run', tabs: [['overview', 'Overview'], ['turns', 'Turns']] },
  { id: 'lenses', label: 'Lenses', tabs: [['quality', 'Quality'], ['incidents', 'Incidents'], ['warnings', 'Safety'], ['cost', 'Cost and savings']] },
  // The deep views, clustered by the question each answers (owner 2026-11-29): how it executed, what it carried, what to do next.
  { id: 'exec', label: 'How it ran', tabs: [['trace', 'Trace'], ['agents', 'Agents'], ['lineage', 'Lineage']] },
  { id: 'carried', label: 'What it carried', tabs: [['context', 'Context'], ['heatmap', 'Heatmap'], ['health', 'Health']] },
  { id: 'act', label: 'Next', tabs: [['advisor', 'Advisor']] },
]
export const RUN_TABS = RUN_TAB_GROUPS.flatMap((g) => g.tabs.map(([id, label]) => ({ id, label, group: g.id })))

/** The merged tabs: the views of each (id, label), the one shown by default, and the one a bare old ?tab=<id> link meant. */
export const RUN_TAB_VIEWS = {
  turns: { views: [['events', 'Events'], ['table', 'Table']], default: 'events', bare: 'table' },
  trace: { views: [['requests', 'Requests'], ['spans', 'Spans']], default: 'requests', bare: 'requests' },
  agents: { views: [['list', 'List'], ['graph', 'Graph']], default: 'list', bare: 'list' },
}
/** Old tab ids that no longer have a tab: the tab and view they now open. */
export const RUN_TAB_ALIASES = {
  timeline: { tab: 'turns', view: 'events' },
  spans: { tab: 'trace', view: 'spans' },
  topology: { tab: 'agents', view: 'graph' },
}
/** ?tab= and ?view= -> the tab to show and its view ('' for a tab without views). An unknown tab is the overview. A merged tab without a
 *  valid view opens what the bare old link meant (?tab=turns = the Table, as before the merge). */
export function resolveRunTab(tabParam, viewParam) {
  const al = RUN_TAB_ALIASES[tabParam]
  if (al) return { ...al }
  const mv = RUN_TAB_VIEWS[tabParam]
  if (mv) return { tab: tabParam, view: mv.views.some(([v]) => v === viewParam) ? viewParam : mv.bare }
  return { tab: RUN_TABS.some((t) => t.id === tabParam) ? tabParam : 'overview', view: '' }
}
/** The pre-merge tab id of a tab + view: the key of the per-view texts (ds/runStory RUN_TAB_WHY, ds/runSource TAB_SURFACES). */
export function viewKey(tab, view) {
  const hit = Object.entries(RUN_TAB_ALIASES).find(([, a]) => a.tab === tab && a.view === view)
  if (hit) return hit[0]
  return tab
}
/** The view remembered for a merged tab (localStorage, per tab); the tab's default when none or storage is unavailable. */
export function loadTabView(tab, storage) {
  const mv = RUN_TAB_VIEWS[tab]
  if (!mv) return ''
  try {
    const st = storage || (typeof localStorage !== 'undefined' ? localStorage : null)
    const v = st && st.getItem(`cc.runtab.view.${tab}`)
    if (mv.views.some(([id]) => id === v)) return v
  } catch { /* storage blocked: use the default */ }
  return mv.default
}
export function saveTabView(tab, view, storage) {
  if (!RUN_TAB_VIEWS[tab]) return
  try {
    const st = storage || (typeof localStorage !== 'undefined' ? localStorage : null)
    if (st) st.setItem(`cc.runtab.view.${tab}`, view)
  } catch { /* storage blocked: the choice lasts for this page only */ }
}

export const RUN_WINDOWS = [
  { id: '24h', label: '24h', hours: 24 },
  { id: '7d', label: '7 days', hours: 168 },
  { id: '30d', label: '30 days', hours: 720 },
]

export function fmtUsd(v) {
  return fmtMoney(num(v))   // the one money rule (ds/format.js)
}

/** An LLM cost; ≈ when it includes usage rows priced without their 1-hour cache-write split (before 2026-10-11). */
export function fmtCost(v, approximate) {
  return (approximate ? '≈' : '') + fmtUsd(v)
}

/** The label of a figure's scope: "lifetime" (every usage row of the run) or "in window" (rows in the window). */
export function scopeLabel(scope) {
  return scope === 'lifetime' ? 'lifetime' : scope === 'window' ? 'in window' : ''
}

/** Models a run family called, with call counts: "opus-5-5 ×5,877 · sonnet-5-5 ×1,818". */
export function fmtModelsUsed(list) {
  return arr(list).map((m) => `${String(m.model || '?').replace('claude-', '')} ×${num(m.requests).toLocaleString('en-US')}`).join(' · ')
}

/** "showing N of M" for a capped list ("" when everything is shown). */
export function showingOf(shown, total) {
  return num(total) > num(shown) ? `showing ${num(shown).toLocaleString('en-US')} of ${num(total).toLocaleString('en-US')}` : ''
}

export function fmtTokens(v) {
  const n = num(v)
  if (n < 1000) return String(Math.round(n))
  if (n < 1e6) return (n / 1000).toFixed(1) + 'k'
  return (n / 1e6).toFixed(2) + 'M'
}

/* Tokens removed by AQ's compression on a request row: '−1.2k tok' when > 0, else '' (row shows nothing). */
export function fmtSaved(tokens) {
  const n = num(tokens)
  return n > 0 ? `−${fmtTokens(n)} tok` : ''
}

/* A compression figure on a tile/column: tokens, '0' for none (never blank). */
export const fmtCompressed = (tokens) => fmtTokens(Math.max(0, num(tokens)))

/* Compression total with '≈ ' when some of it was estimated from older traces (approx requests > 0). */
export const fmtCompressedApprox = (tokens, approxRequests) => (num(approxRequests) > 0 ? '≈ ' : '') + fmtCompressed(tokens)
export const APPROX_SUFFIX = '(estimated from older traces)'
export const APPROX_REQUEST_NOTE = 'Per-request savings unavailable for requests recorded before compression tracking.'

/* Percent with one decimal ('0%' for none / bad input). */
export function fmtPct(v) {
  const n = num(v)
  return n > 0 ? `${n.toFixed(1)}%` : '0%'
}

export function fmtDuration(seconds) {
  const s = Math.round(Math.max(0, num(seconds)))  // round first so 59.6 becomes 1m 0s, not 60s
  if (s < 60) return `${s}s`
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`
}

export function fmtWhen(iso) {
  return fmtTime(iso, { empty: '-' })   // local time with its zone abbreviation (ds/format.js); utcTitle(iso) is the hover
}

/* Last activity of a session: its family's last request (family_ended_at), else its own end, else its start. */
const activityOf = (r) => Date.parse(r.family_ended_at || r.ended_at || r.started_at || '') || 0
const SORT_VALUE = {
  activity: activityOf,
  started_at: (r) => Date.parse(r.started_at || '') || 0,
  duration: (r) => num(r.duration_s),
  turns: (r) => num(r.turns),
  subagents: (r) => num(r.subagents),
  cost: (r) => num(r.total_cost_usd),
  cache_misses: (r) => num(r.total_cache_misses),
  warnings: (r) => num(r.total_warnings),
  compression: (r) => num(r.total_compression_tokens_saved),
  guard: (r) => num(r.guard_warnings) + num(r.guard_blocks),
}
export const RUN_SORT_KEYS = Object.keys(SORT_VALUE)

/* UI sort key -> /api/runs `sort` (server ranks DESC only; keys it can't rank fall back to 'recent'). */
const SERVER_SORT = { activity: 'recent', started_at: 'started', cost: 'cost', cache_misses: 'misses', duration: 'duration', compression: 'compression' }
export const serverSortFor = (key) => SERVER_SORT[key] || 'recent'  // newest activity first by default
/* True when the server's top-N for this sort is exactly the top-N the table shows. */
export const serverRanks = (key, dir) => dir !== 'asc' && key in SERVER_SORT

export function sortRuns(runs, key, dir = 'desc') {
  const val = SORT_VALUE[key] || SORT_VALUE.activity
  const sign = dir === 'asc' ? 1 : -1
  return arr(runs)
    .map((r, i) => [r, i])
    .sort((a, b) => (val(a[0]) - val(b[0])) * sign || a[1] - b[1])
    .map((p) => p[0])
}

const timeOf = (v) => Date.parse(v || '') || 0

/* Newest first: turns from the latest to turn 1 (the server already returns them so; this keeps an older
   payload right), and the events inside a turn newest first. Ties keep the incoming order. */
export function turnsNewestFirst(turns) {
  return arr(turns)
    .map((t) => ({ ...t, events: t && t.events ? newestFirst(t.events, (e) => timeOf(e.time)) : t && t.events }))
    .map((t, i) => [t, i])
    .sort((a, b) => num(b[0].turn_seq) - num(a[0].turn_seq) || a[1] - b[1])
    .map((p) => p[0])
}

/* `list` newest first by `at(item)`; ties keep the incoming order. */
export function newestFirst(list, at) {
  return arr(list).map((x, i) => [x, i]).sort((a, b) => at(b[0]) - at(a[0]) || a[1] - b[1]).map((p) => p[0])
}

/* Overview rows, newest first and grouped: each turn (latest first) followed directly by the subagents it spawned
   (newest first); `child.first_turn` is the turn of the subagent's first request. Subagents without a known turn
   (or whose turn is not listed) go last, newest first. -> [{kind: 'turn'|'child', turn?, child?}] */
export function overviewRows(turns, children) {
  const kids = arr(children)
  const byTurn = new Map()
  const known = new Set(arr(turns).map((t) => num(t.turn_seq)))
  const orphans = []
  for (const c of kids) {
    const t = c.first_turn === null || c.first_turn === undefined ? null : num(c.first_turn)
    if (t === null || !known.has(t)) { orphans.push(c); continue }
    if (!byTurn.has(t)) byTurn.set(t, [])
    byTurn.get(t).push(c)
  }
  const newest = (list) => newestFirst(list, (c) => timeOf(c.started_at))
  const out = []
  for (const t of turnsNewestFirst(turns)) {
    out.push({ kind: 'turn', turn: t })
    for (const c of newest(byTurn.get(num(t.turn_seq)) || [])) out.push({ kind: 'child', child: c })
  }
  for (const c of newest(orphans)) out.push({ kind: 'child', child: c })
  return out
}

/* The main agent first, then the subagents newest first (by start). */
export function agentsNewestFirst(agents) {
  const list = arr(agents)
  return [...list.filter((a) => a.main), ...newestFirst(list.filter((a) => !a.main), (a) => timeOf(a.started_at))]
}

/* [{turn, agents: [{run_id, label, requests}]}] with the latest turn first; inside a turn the agents keep the
   `agents` order (root first, then subagents newest first) and each agent's requests run newest first. */
export function groupRequests(requests, agents) {
  const order = new Map(arr(agents).map((a, i) => [a.run_id, i]))
  const label = new Map(arr(agents).map((a) => [a.run_id, a.label]))
  const turns = new Map()
  for (const r of arr(requests)) {
    const t = num(r.turn_seq)
    if (!turns.has(t)) turns.set(t, new Map())
    const g = turns.get(t)
    const id = r.run_id || ''
    if (!g.has(id)) g.set(id, [])
    g.get(id).push(r)
  }
  const rank = (id) => (order.has(id) ? order.get(id) : 1e9)
  return [...turns.keys()].sort((a, b) => b - a).map((t) => ({
    turn: t,
    agents: [...turns.get(t).entries()]
      .sort((a, b) => rank(a[0]) - rank(b[0]))
      .map(([id, reqs]) => ({ run_id: id, label: label.get(id) || id.slice(0, 8),
        requests: newestFirst(reqs, (r) => timeOf(r.created_at)) })),
  }))
}

export function runTabUrl(runId, tab = 'overview', extra = {}) {
  // An old tab id becomes its merged tab plus view. The old bare ?tab=turns (the table) says so explicitly, because a link without a
  // view is read as the tab's bare-link view. A caller's own `view` wins.
  const al = RUN_TAB_ALIASES[tab]
  const view = (extra && extra.view) || (al ? al.view : tab === 'turns' ? 'table' : '')
  const p = new URLSearchParams({ tab: al ? al.tab : tab })
  const all = { ...(extra || {}), ...(view ? { view } : {}) }
  for (const k of Object.keys(all).sort()) {
    const v = all[k]
    if (v !== undefined && v !== null && v !== '') p.set(k, String(v))
  }
  return `/runs/${encodeURIComponent(runId)}?${p.toString()}`
}

const UUID_RE = /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/
export const isUuid = (v) => typeof v === 'string' && UUID_RE.test(v)

/* Where an old page's URL now lives: a fixed path, a run found by span, or a run found by request. */
export function legacyTarget(pathname, search) {
  const q = new URLSearchParams(search || '')
  if (pathname === '/agent-run') {
    const span = q.get('span') || ''
    return isUuid(span) ? { kind: 'span', id: span, tab: 'timeline' } : { kind: 'to', to: '/runs' }
  }
  if (pathname === '/trace') {
    const req = q.get('request') || ''
    return isUuid(req) ? { kind: 'request', id: req } : { kind: 'to', to: '/' }
  }
  if (pathname === '/handoffs' || pathname === '/context-analytics') return { kind: 'to', to: '/runs' }
  return null
}

export function notesFor(requestId, notes) {
  const all = arr(notes)
  return {
    incoming: all.filter((n) => n && n.reader_request_id === requestId),
    outgoing: all.filter((n) => n && n.writer_request_id === requestId),
  }
}

/* Fetch JSON; non-2xx and non-JSON bodies become an Error with the server's fixed message (or the status).
   `fetcher` is injectable for tests. */
export async function fetchJson(path, fetcher = apiFetch) {
  const r = await fetcher(path)
  let body = null
  try { body = await r.json() } catch { body = null }
  if (!r.ok || !body || typeof body !== 'object' || body.error) {
    // One place words a failure (ds/errorWords.js): a code becomes a sentence, a bare status becomes a sentence, the code stays on the Error for support.
    const raw = (body && (body.error || (typeof body.detail === 'string' && body.detail))) || ''
    const err = new Error(r.status === 401 ? 'Not authorized — sign in again.' : errorWords(raw ? String(raw) : { status: r.status }))
    err.status = r.status
    if (typeof raw === 'string' && /^[a-z][a-z0-9_]+$/.test(raw)) err.code = raw
    throw err
  }
  return body
}

/* The sentence for any caught value: what happened and what to do, never raw JavaScript text. */
export const errText = (e) => errorWords(e)

/* URL `turn` value -> an integer string in 0..1,000,000 (the API's range), or '' (anything else would be a 422). */
export const cleanTurn = (v) => (typeof v === 'string' && /^\d{1,7}$/.test(v) && Number(v) <= 1000000 ? String(Number(v)) : '')

/* URL id value -> canonical lower-case uuid, or '' when it is not one. */
export const cleanUuid = (v) => (isUuid(v) ? v.toLowerCase() : '')

/* ── Run timeline (GET /api/runs/{id}/timeline) ── */

/* Visual kind of a timeline event: tool_ok | tool_error | tool_open | agent | request | handoff. */
export function timelineKind(ev) {
  const k = ev && ev.kind
  if (k === 'request' || k === 'handoff') return k
  if (k === 'subagent') return 'agent'
  if (ev && ev.status === 'error') return 'tool_error'
  if (k === 'agent') return 'agent'
  if (ev && ev.status === 'open') return 'tool_open'
  // A finished call without a recorded error status is not a success: shown apart (grey '?').
  if (ev && ev.status === 'ok') return 'tool_ok'
  return 'tool_unknown'
}

/* Milliseconds since the turn started -> '+12.3s' / '+2m 05s'; '' when not a number. */
export function fmtRel(ms) {
  const n = Number(ms)
  if (ms === null || ms === undefined || ms === '' || !Number.isFinite(n)) return ''
  const s = Math.max(0, n) / 1000
  if (s < 60) return `+${s.toFixed(1)}s`
  const m = Math.floor(s / 60)
  return `+${m}m ${String(Math.floor(s % 60)).padStart(2, '0')}s`
}

/* Width (%) of a duration bar relative to the longest in its turn: 0 without a duration, else 2..100. */
export function barPct(duration, max) {
  const d = num(duration)
  const m = num(max)
  if (d <= 0 || m <= 0) return 0
  return Math.max(2, Math.min(100, Math.round((d / m) * 100)))
}

/* The turn's events with each handoff note inserted right after the request that read the report
   (notes come from /api/runs/{id}/handoffs, already fetched once by RunPage). */
export function withHandoffs(events, notes) {
  const byReader = new Map()
  for (const n of arr(notes)) {
    if (!n || !n.reader_request_id) continue
    if (!byReader.has(n.reader_request_id)) byReader.set(n.reader_request_id, [])
    byReader.get(n.reader_request_id).push(n)
  }
  const out = []
  for (const e of arr(events)) {
    out.push(e)
    if (e && e.kind === 'request') {
      for (const n of byReader.get(e.request_id) || []) out.push({ kind: 'handoff', note: n, time: e.time, run_id: e.run_id })
    }
  }
  return out
}

/* Turns expanded on first render: the deep-linked one when it exists; all of them when the run is small
   (<= 300 events); otherwise the latest turn. */
export function initialOpenTurns(turns, turnParam) {
  const list = arr(turns)
  const want = turnParam === '' || turnParam === null || turnParam === undefined ? null : Number(turnParam)
  if (want !== null && list.some((t) => t.turn_seq === want)) return new Set([want])
  const total = list.reduce((a, t) => a + arr(t.events).length, 0)
  if (total <= 300) return new Set(list.map((t) => t.turn_seq))
  return new Set(list.length ? [Math.max(...list.map((t) => num(t.turn_seq)))] : [])
}

/* Where /agent-run?span= lands: the span's top-level run on the Timeline tab, at the span's turn when known
   (`found` is the /api/runs/by-span payload). */
export function spanRedirectUrl(found, tab = 'timeline') {
  if (!found || !isUuid(found.run_id)) return '/runs'
  const t = found.turn_seq
  return runTabUrl(found.run_id, tab, Number.isInteger(t) && t >= 0 ? { turn: t } : {})
}

/* The run page's "Classic view" link: the classic Agent Run page on the run's first legacy run span. */
export const classicUrl = (spanId) => (isUuid(spanId) ? `/classic/agent-run?span=${spanId.toLowerCase()}` : '/classic/agent-run')

/* Child runs: a subagent was spawned by a tool call (tool_use_id); a child without one is a side call or another
   conversation of the session's main agent (linked by session). */
export const childKind = (c) => (c && c.tool_use_id ? 'subagent' : 'side call')
export function childLabel(c) {
  // The Task description (agent_name) when recorded, else the start of the prompt (title).
  const name = (c && (c.agent_name || c.title || c.tool_use_id)) || String((c && c.run_id) || '').slice(0, 8)
  return childKind(c) === 'subagent' ? name : `side call · ${(c && c.title) || String((c && c.run_id) || '').slice(0, 8)}`
}
export function childCounts(r) {
  const side = num(r && r.side_calls)
  return `${num(r && r.subagents)} subagent(s)` + (side ? ` · ${side} side call(s)` : '')
}

/* ── Run health (GET /api/runs/{id}/health) ── */

/* Chart colors (dataviz reference palette, dark steps; validated against the app's dark surface):
   one series hue for magnitude, status hues only where the color means good/bad (always with icon + label). */
export const HEALTH_COLORS = { series: '#3987e5', critical: '#d03b3b', good: '#0ca30c', muted: '#898781' }

/* Milliseconds -> '850ms' / '1.2s' / '2m 05s'; '-' when unknown. */
export function fmtMs(ms) {
  if (ms === null || ms === undefined || ms === '' || !Number.isFinite(Number(ms))) return '-'
  const n = Math.max(0, Number(ms))
  if (n < 1000) return `${Math.round(n)}ms`
  if (n < 60000) return `${(n / 1000).toFixed(1)}s`
  return `${Math.floor(n / 60000)}m ${String(Math.floor((n % 60000) / 1000)).padStart(2, '0')}s`
}

/* Share of `max` as a width/height percent (0..100); 0 for no value. Tiny non-zero values get 1%. */
export function pctOf(v, max) {
  const d = num(v)
  const m = num(max)
  if (d <= 0 || m <= 0) return 0
  return Math.max(1, Math.min(100, (d / m) * 100))
}

/* Tool latency rows, sorted by p95 (slowest first): bar geometry relative to the slowest p95. */
export function toolLatencyRows(tools) {
  const list = arr(tools).filter((t) => t && t.name)
  const max = Math.max(0, ...list.map((t) => num(t.p95_ms)), ...list.map((t) => num(t.p50_ms)))
  return list
    .map((t, i) => [t, i])
    .sort((a, b) => num(b[0].p95_ms) - num(a[0].p95_ms) || a[1] - b[1])
    .map(([t]) => ({ ...t, p50Pct: pctOf(t.p50_ms, max), p95Pct: Math.max(pctOf(t.p50_ms, max), pctOf(t.p95_ms, max)) }))
}

/* Error rate as text: '12.5%' when recorded, 'not recorded' when the tool's calls carry no error status. */
export function fmtErrorRate(tool) {
  if (!tool || !tool.error_tracked || tool.error_rate === null || tool.error_rate === undefined) return 'not recorded'
  const p = num(tool.error_rate) * 100
  return p > 0 && p < 0.1 ? '<0.1%' : `${p.toFixed(1)}%`
}

export const FAILURE_NOT_RECORDED = 'Failure data not recorded for this run (recorded after the proxy upgrade).'
export const FAILURE_PARTIAL = 'Failure data recorded for some tool calls only (older calls carry no error status).'

/* Notice for the failure_data state: '' when every call was tracked. */
export function failureNotice(state) {
  if (state === 'tracked') return ''
  if (state === 'partial') return FAILURE_PARTIAL
  return FAILURE_NOT_RECORDED
}

export const REASON_LABELS = {
  tool_error: 'tool error', retry: 'retry', blocked: 'blocked', warned: 'warned', cache_miss: 'cache miss',
}
export const fmtReasons = (reasons) => arr(reasons).map((r) => REASON_LABELS[r] || String(r)).join(', ')

/* Agent status badge: label, icon and status color (never color alone). */
export function agentStatusStyle(status) {
  if (status === 'ok') return { label: 'ok', icon: '✓', color: HEALTH_COLORS.good }
  if (status === 'failed') return { label: 'failed', icon: '✕', color: HEALTH_COLORS.critical }
  return { label: 'unknown', icon: '?', color: HEALTH_COLORS.muted, title: 'No error data recorded and nothing else signals a failure' }
}

/* Turn columns: height relative to the longest turn; wrong turns flagged. */
export function turnHealthBars(turns) {
  const list = arr(turns)
  const max = Math.max(0, ...list.map((t) => num(t.duration_s)))
  return list.map((t) => ({ ...t, heightPct: pctOf(t.duration_s, max), wrong: !!t.wrong }))
}

/* Tool errors of an agent or turn: '–' without tool calls, 'not recorded' when none of its calls carries an
   error status, the count when all do, and the count with the tracked share when only some do. */
export function fmtToolErrors(errors, tracked, calls) {
  const c = num(calls)
  const t = num(tracked)
  if (c <= 0) return '–'
  if (t <= 0) return 'not recorded'
  if (t < c) return `${num(errors)} (${t}/${c} tracked)`
  return String(num(errors))
}

/* A turn's name: 'Turn N', or 'before first turn' for turn 0 (rows before the first turn / unknown). */
export const turnLabel = (seq) => (num(seq) > 0 ? `Turn ${num(seq)}` : 'before first turn')
/* Short axis tick for a turn column ('pre' for turn 0, else the number). */
export const turnTick = (seq) => (num(seq) > 0 ? String(num(seq)) : 'pre')

/* Header note on wrong-turn counts when tool errors were not (fully) recorded: '' when they were. */
export function wrongTurnsNote(failureData) {
  if (failureData === 'tracked') return ''
  return failureData === 'partial' ? 'tool errors partly recorded' : 'tool errors not recorded'
}


/* ── Agent map (GET /api/runs/{id}/agents) ── */

/* Dots, most urgent first. Status hues from the dataviz reference status palette (fixed, never themed;
   CVD and contrast checked against the dark surface #1a1a19); each ships with an icon and a label. */
export const AGENT_DOTS = ['running', 'failed', 'warn', 'done']
const AGENT_DOT_STYLE = {
  running: { color: '#0ca30c', icon: '●', label: 'running', title: 'Activity in the last 2 minutes (or waiting on a running subagent); shown even when the agent also has a failure, which its card lists' },
  failed: { color: '#d03b3b', icon: '✕', label: 'failed', title: 'Blocked, its last tool call failed, or its Task call failed (same rule as the Health tab)' },
  warn: { color: '#fab219', icon: '!', label: 'retry / cache miss', title: 'Finished with retries or cache misses' },
  done: { color: '#898781', icon: '✓', label: 'finished', title: 'Finished; nothing signals a failure' },
}
export const agentDotStyle = (dot) => AGENT_DOT_STYLE[dot] || AGENT_DOT_STYLE.done

export const AGENT_SORTS = [
  { id: 'started_at', label: 'start' }, { id: 'cost', label: 'cost' }, { id: 'duration', label: 'duration' },
  { id: 'failures', label: 'failures' }, { id: 'name', label: 'name' },
]
export const AGENT_FILTERS = [
  { id: 'all', label: 'all' }, { id: 'running', label: 'running' }, { id: 'failed', label: 'failed' },
  { id: 'warn', label: 'retry / miss' }, { id: 'subagents', label: 'subagents' }, { id: 'side', label: 'side calls' },
]
/* Top-level branches shown before "show more". */
export const AGENT_MAP_PAGE = 60

const isFailed = (a) => a.dot === 'failed' || a.status === 'failed'
const AGENT_FILTER_FN = {
  all: () => true,
  running: (a) => !!a.running,
  failed: isFailed,
  warn: (a) => a.dot === 'warn',
  subagents: (a) => a.kind !== 'side',
  side: (a) => a.kind === 'side',
}

/* The agent payload as a tree for the map: { root, branches: [{agent, match, children}], total, shown, hidden }.
   Siblings are sorted by `sort`; `filter` / `query` (name, title or type) keep a matching agent and its
   ancestors (match=false marks an ancestor kept for context); `limit` pages the top-level branches. */
export function agentMapTree(agents, { sort = 'started_at', filter = 'all', query = '', limit = AGENT_MAP_PAGE } = {}) {
  const list = arr(agents).filter((a) => a && a.run_id)
  const root = list.find((a) => a.kind === 'main' || !a.parent_id) || null
  if (!root) return { root: null, branches: [], total: 0, shown: 0, hidden: 0 }
  const ids = new Set(list.map((a) => a.run_id))
  const kids = new Map()
  for (const a of list) {
    if (a === root) continue
    const p = a.parent_id && ids.has(a.parent_id) && a.parent_id !== a.run_id ? a.parent_id : root.run_id
    if (!kids.has(p)) kids.set(p, [])
    kids.get(p).push(a)
  }
  const fn = AGENT_FILTER_FN[filter] || AGENT_FILTER_FN.all
  const q = String(query || '').trim().toLowerCase()
  const hit = (a) => fn(a) && (!q || [a.name, a.title, a.agent_type].some((v) => String(v || '').toLowerCase().includes(q)))
  const t = (a) => Date.parse(a.started_at || '') || 0
  const seen = new Set([root.run_id])
  let shown = 0
  const build = (a) => {
    const children = []
    for (const k of kids.get(a.run_id) || []) {
      if (seen.has(k.run_id)) continue
      seen.add(k.run_id)
      const n = build(k)
      if (n) children.push(n)
    }
    const match = hit(a)
    if (!match && !children.length) return null
    shown += 1
    let failed = isFailed(a) ? 1 : 0
    let errors = num(a.tool_errors)
    for (const c of children) { failed += c.failed; errors += c.errors }
    return { agent: a, match, children, failed, errors }
  }
  const cmp = {
    started_at: (x, y) => t(y.agent) - t(x.agent),
    cost: (x, y) => num(y.agent.cost_usd) - num(x.agent.cost_usd),
    duration: (x, y) => num(y.agent.duration_s) - num(x.agent.duration_s),
    failures: (x, y) => (y.failed - x.failed) || (y.errors - x.errors),
    name: (x, y) => String(x.agent.name || '').localeCompare(String(y.agent.name || ''), undefined, { sensitivity: 'base' }),
  }[sort] || ((x, y) => t(y.agent) - t(x.agent))
  const order = (nodes) => {
    nodes.sort((x, y) => cmp(x, y) || t(y.agent) - t(x.agent) || String(x.agent.run_id).localeCompare(String(y.agent.run_id)))
    for (const n of nodes) order(n.children)
    return nodes
  }
  const top = []
  for (const k of kids.get(root.run_id) || []) {
    if (seen.has(k.run_id)) continue
    seen.add(k.run_id)
    const n = build(k)
    if (n) top.push(n)
  }
  order(top)
  const lim = Math.max(1, num(limit) || AGENT_MAP_PAGE)
  return { root, branches: top.slice(0, lim), total: list.length - 1, shown, hidden: Math.max(0, top.length - lim) }
}

/* ── Advisor ── */
export const SEVERITY_STYLE = {
  high: { label: 'High', color: '#d03b3b' },
  medium: { label: 'Medium', color: '#d9a400' },
  low: { label: 'Low', color: '#898781' },
}
export const severityStyle = (s) => SEVERITY_STYLE[s] || SEVERITY_STYLE.low

/* "≈$12.30", "if ≈$0.50" (assumes a cheaper model does the job) or "2m 5s lost" (time-only findings). */
export function fmtSaving(f) {
  if (!f) return ''
  if (f.usd_saved_est !== null && f.usd_saved_est !== undefined) return `${f.if_estimate ? 'if ' : ''}≈${fmtUsd(f.usd_saved_est)}`
  if (f.time_lost_s !== null && f.time_lost_s !== undefined) return `${fmtDuration(f.time_lost_s)} lost`
  return ''
}

/* Where an evidence chip links: a request -> Execution Trace, a turn/span -> Timeline turn, a run -> its page. */
export function advisorEvidenceUrl(ev, rootRunId) {
  if (!ev || !isUuid(rootRunId)) return null
  const root = rootRunId.toLowerCase()
  const t = ev.turn_seq
  const turn = Number.isInteger(t) && t >= 0 && t <= 1000000 ? { turn: t } : {}
  if (ev.kind === 'request') return isUuid(ev.request_id) ? runTabUrl(root, 'trace', { request: ev.request_id.toLowerCase() }) : null
  if (ev.kind === 'run') return isUuid(ev.run_id) ? runTabUrl(ev.run_id.toLowerCase(), 'overview') : null
  // turn_seq counts turns of the run the evidence names (a subagent's own turns), so open that run's timeline.
  if (ev.kind === 'turn' || ev.kind === 'span') return runTabUrl(isUuid(ev.run_id) ? ev.run_id.toLowerCase() : root, 'timeline', turn)
  return null
}

const _has = (v) => v !== null && v !== undefined

/* "≈$0.12 each" per occurrence; " if" when the saving assumes a cheaper model does the job. */
export function fmtPerOccurrence(f) {
  if (!f || !_has(f.usd_per_occurrence)) return ''
  return `≈${fmtUsd(f.usd_per_occurrence)} each${f.if_estimate ? ' if' : ''}`
}

/* The Advisor summary line: "2 findings · ≈$1.20 estimated savings (of which ≈$0.50 if cheaper models
   suffice) · 3m lost". Savings and time only when above zero; nothing about savings without findings. */
export function advisorSummary(findings, totals) {
  const list = Array.isArray(findings) ? findings : []
  const n = list.length
  const parts = [`${n} finding${n === 1 ? '' : 's'}`]
  if (!n) return parts[0]
  const usd = num((totals || {}).usd_saved_est)
  const lost = num((totals || {}).time_lost_s)
  if (usd > 0) {
    const ifUsd = list.reduce((s, f) => s + (f && f.if_estimate && _has(f.usd_saved_est) ? num(f.usd_saved_est) : 0), 0)
    parts.push(`≈${fmtUsd(usd)} estimated savings${ifUsd > 0 ? ` (of which ≈${fmtUsd(ifUsd)} if cheaper models suffice)` : ''}`)
  }
  if (lost > 0) parts.push(`${fmtDuration(lost)} lost`)
  return parts.join(' · ')
}

/* POST JSON; same error handling as fetchJson (fixed server messages). */
export function postJson(path, body, fetcher = apiFetch) {
  return fetchJson(path, (p) => fetcher(p, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }))
}

export function advisorActionBody(f, runId, applied) {
  const b = { finding_key: f.key, applied: !!applied }
  if (isUuid(runId)) b.run_id = runId.toLowerCase()
  return JSON.stringify(b)
}

export const fmtApplied = (a) => (a && a.applied_at ? `Applied ${fmtWhen(a.applied_at)}` : '')

/* Rules whose findings are per session (rule 6 is computed per run view, rule 3 keys are Task names): the
   weekly scan can't compare them before and after a fix. */
export const PER_SESSION_RULES = ['repeated_reads', 'redone_agents']

export function fmtAppliedBeforeAfter(a) {
  const rule = String((a && a.finding_key) || '').split(':', 1)[0]
  if (PER_SESSION_RULES.includes(rule)) return 'before/after not applicable'
  return fmtBeforeAfter(a && a.before_after)
}

/* "Reviews on Opus — 23 in 4 sessions — if ≈$41.00" */
export function fmtFixLine(g) {
  const n = num(g.runs_total)
  return `${g.title} — ${num(g.occurrences)} in ${n} session${n === 1 ? '' : 's'} — ${fmtSaving(g)}`
}

export function fmtBeforeAfter(ba) {
  if (!ba) return ''
  const has = (x) => x !== null && x !== undefined
  const v = (x) => (ba.unit === 'seconds' ? fmtDuration(x) : `≈${fmtUsd(x)}`)
  const before = has(ba.before_per_week) ? `before ${v(ba.before_per_week)}/wk` : null
  const after = has(ba.after_per_week) ? `after ${v(ba.after_per_week)}/wk` : null
  if (!before && !after) return 'no data to compare yet (before/after, not controlled)'
  if (!after) return `${before} → after: less than a day since it was applied (before/after, not controlled)`
  if (!before) return `${after} (no data before it was applied; before/after, not controlled)`
  return `${before} → ${after} (before/after, not controlled)`
}

/* ── Runaway guard ── */
export function sendJson(path, method, body, fetcher = apiFetch) {
  const init = { method, headers: { 'Content-Type': 'application/json' } }
  if (body !== undefined) init.body = JSON.stringify(body)
  return fetchJson(path, (p) => fetcher(p, init))
}

export function fmtGuardValue(unit, v) {
  if (v === null || v === undefined || v === '') return 'off'
  return unit === 'usd' ? fmtUsd(v) : String(Math.round(num(v)))
}

const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`

export function fmtGuardTile(s) {
  const w = num(s && s.warnings), b = num(s && s.blocks)
  return { value: w + b, sub: `${plural(w, 'warning')} · ${plural(b, 'block')} this week`,
    tone: w ? 'text-amber-300' : 'text-white' }   // a block is enforcement working: informational, never the unhealthy colour
}

/* Overview Guard tile including its load state: {value, sub, tone}. `summary`/`restart` hold the last loaded data
   (null until the first success), `summaryErr`/`restartErr` the latest refresh error ('' when it succeeded). A tile that
   never loaded says so instead of showing a confident 0; a failed refresh keeps the last value and marks it stale. */
export function guardTileState(summary, summaryErr, restart, restartErr) {
  const restartText = restart ? fmtRestart(restart) : restartErr ? 'proxy status unavailable' : 'checking proxy…'
  const restartPart = restart && restartErr ? `${restartText} (stale)` : restartText
  if (!summary) {
    if (summaryErr) return { value: '—', sub: `couldn't load guard events: ${summaryErr} · ${restartPart}`, tone: 'text-gray-500' }
    return { value: '…', sub: `loading · ${restartPart}`, tone: 'text-gray-500' }
  }
  const t = fmtGuardTile(summary)
  return { value: t.value, sub: `${t.sub}${summaryErr ? ' (stale — refresh failed)' : ''} · ${restartPart}`, tone: t.tone }
}

export function fmtRestart(st) {
  if (!st || !st.reachable) return 'proxy not reachable'
  const ck = st.checkpoint
  if (st.safe_to_restart && ck && ck.state === 'recoverable' && num(st.active_sessions) > 0) {
    return `safe to restart now — ${plural(num(st.active_sessions), 'active session')} resume${num(st.active_sessions) === 1 ? 's' : ''} on the cached prefix`
  }
  if (st.safe_to_restart) return 'safe to restart now'
  return `${plural(num(st.active_sessions), 'active session')} — restarting now re-caches ≈${fmtUsd(st.recache_usd)}`
}

/* The restart panel's checkpoint line (C3 R3 CR17): '' when the proxy does not report one. */
export function fmtCheckpoint(st) {
  const ck = st && st.reachable ? st.checkpoint : null
  if (!ck) return ''
  if (!ck.enabled) return `checkpoint: off${ck.off_reason ? ` (${ck.off_reason})` : ''} — a restart re-caches warm sessions`
  const age = ck.flushed_age_s == null ? 'not flushed yet' : `flushed ${Number(ck.flushed_age_s).toFixed(1)} s ago`
  if (ck.state === 'unhealthy') return `checkpoint: on, unhealthy (${age}) — a restart re-caches warm sessions`
  return `checkpoint: on, ${age}`
}

export function guardLimitRows(limits) {
  return arr(limits).map((l) => {
    const used = num(l.used)
    const warn = l.warn == null ? null : num(l.warn)
    const block = l.block == null ? null : num(l.block)
    const cap = block ?? warn
    const pct = cap ? Math.min(100, Math.round((used / cap) * 100)) : 0
    const tone = !l.enabled ? 'muted' : block != null && used >= block ? 'critical' : warn != null && used >= warn ? 'warn' : 'ok'
    // repeat crossing: the next warning (the engine's next_warn_at) keeps the number visible between warnings
    const next = l.enabled && l.next_warn_at != null && warn != null && used >= warn && (block == null || used < block)
      ? `next warning at ${fmtGuardValue(l.unit, num(l.next_warn_at))}` : ''
    return { ...l, pct, tone, next, text: `${fmtGuardValue(l.unit, used)} of ${fmtGuardValue(l.unit, cap)}` }
  })
}

/* Run-page Guard strip buttons from GET /api/runs/{id}/guard -> [{label, target, stop, what}]. A stopped run offers
   Resume for whatever is stopped; a stopped subagent also keeps "Stop run and subagents" (its parent run may still be running). */
export function guardStripActions(d) {
  if (!d) return []
  const session = { label: 'Stop run and subagents', target: d.root_run_id, stop: true, what: 'this run (incl. subagents)' }
  if (d.stopped) {
    const sessionStopped = d.stopped_run_id === d.root_run_id
    const resume = { label: 'Resume', target: d.stopped_run_id, stop: false, what: sessionStopped ? 'this run' : 'this subagent' }
    return sessionStopped ? [resume] : [resume, session]
  }
  return d.is_subagent
    ? [{ label: 'Stop subagent', target: d.run_id, stop: true, what: 'this subagent', subagent: true }, session]
    : [session]
}

/* What happens when a subagent is blocked or stopped (Guard page and the subagent stop confirmation). */
export const SUBAGENT_BLOCK_NOTE = "A blocked subagent's error goes back to its parent agent, which may start a new subagent — stop the whole run (with its subagents) to halt everything."

/* The confirmation for a Guard strip action (from guardStripActions). */
export function guardActionConfirm(a) {
  if (!a) return ''
  if (!a.stop) return `Resume ${a.what}? Its requests are forwarded again within ~5 s.`
  const q = `Stop ${a.what}? The proxy refuses its next requests with an error in Claude Code (within ~5 s) until you resume it here or on the Safety page.`
  return a.subagent ? `${q}

${SUBAGENT_BLOCK_NOTE}` : q
}

export function guardToast(e) {
  if (!e || e.type !== 'guard_event') return null
  const msg = String(e.message || '').replace(/^(?:AgentQila|Context Compiler) guard: /, '')
  const block = e.action === 'block'
  return { type: block ? 'error' : 'warning', message: `Guard: ${msg}`.slice(0, 300), duration: block ? 10000 : 6000 }
}

/* At most `max` toasts per SSE message, so a burst never floods the screen. */
export const toastsFor = (events, max = 3) => arr(events).map(guardToast).filter(Boolean).slice(0, max)

/* Rate limit across SSE messages: at most `max` guard toasts per `windowMs` (blocks first); the first overflow in a
   window becomes one summary toast pointing at the Guard page, later overflow in that window is dropped (the Guard
   page and the run strips list every event). `now` is injectable for tests. */
export function guardToastLimiter({ max = 3, windowMs = 10000, now = () => Date.now() } = {}) {
  let start = -Infinity, shown = 0, summarized = false
  return (events) => {
    const all = arr(events).map(guardToast).filter(Boolean)
    if (!all.length) return []
    const t = now()
    if (t - start >= windowMs) { start = t; shown = 0; summarized = false }
    const ordered = [...all.filter((x) => x.type === 'error'), ...all.filter((x) => x.type !== 'error')]
    const out = ordered.slice(0, Math.max(0, max - shown))
    shown += out.length
    const extra = ordered.length - out.length
    if (extra > 0 && !summarized) {
      summarized = true
      out.push({ type: 'warning', message: `Guard: ${plural(extra, 'more event')} — see the Safety page`, duration: 6000 })
    }
    return out
  }
}

/* Guard data that failed to refresh: the last loaded copy stays on screen with this note. */
export const staleNote = (err) => (err ? `Showing the last loaded data — refresh failed: ${err}` : '')

/* ── Run titles, origin, active ─────────────────────────────────────────────────────────────────────────── */
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
const CLIENT_NAMES = { claude_code: 'Claude Code', 'claude-code': 'Claude Code', claude: 'Claude Code', embedded_sdk: 'Embedded SDK', '': '', unknown: '' }

/* '<client> run · Oct 14 10:30' (viewer's local time) for a run with no title. Never 'Untitled run'. */
export function fallbackRunTitle(client, startedAt) {
  const key = String(client || '').trim().toLowerCase()
  const label = key in CLIENT_NAMES ? CLIENT_NAMES[key] : key.replace(/[-_]+/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase())
  const name = label ? `${label} run` : 'Run'
  const t = new Date(startedAt || '')
  if (isNaN(t.getTime())) return name
  const hh = String(t.getHours()).padStart(2, '0')
  const mm = String(t.getMinutes()).padStart(2, '0')
  return `${name} · ${MONTHS[t.getMonth()]} ${t.getDate()} ${hh}:${mm}`
}

/* The API title, else the fallback built from client + started_at. */
export const runTitle = (r) => (r && typeof r.title === 'string' && r.title.trim()) || fallbackRunTitle(r && r.client, r && r.started_at)

export const ORIGINS = [
  { id: 'human', label: 'Human' },
  { id: 'agent_message', label: 'Agent message' },
  { id: 'subagent', label: 'Subagent' },
  { id: 'script', label: 'Script / SDK' },
]

/* The origin choices of the Runs filter: the classified origins, the undecided ones, and the runs recorded before
   classification existed (greyed everywhere, left out of every percentage). */
export const ORIGIN_FILTERS = [
  ...ORIGINS,
  { id: 'unknown', label: 'Unknown (could not be decided)' },
  { id: 'legacy', label: 'Recorded before classification' },
]

/* Origin badge of a run: {id, label, sender} or null while the origin is unknown (no guessing). A run recorded before
   classification existed reads 'recorded before classification' (muted); a new run whose origin stayed undecided shows
   Unknown with the reason the server recorded (muted). */
export function originBadge(r) {
  const o = ORIGINS.find((x) => x.id === (r && r.origin))
  if (o) return { id: o.id, label: o.label, sender: o.id === 'agent_message' && r.origin_sender ? String(r.origin_sender) : '' }
  if (r && r.origin === 'legacy') return { id: 'legacy', label: 'recorded before classification', sender: '', muted: true }
  if (r && r.origin === 'unknown' && r.origin_reason) return { id: 'unknown', label: 'Unknown', sender: '', muted: true, reason: String(r.origin_reason) }
  return null
}

/* The client a run shows: 'legacy' (set by the clean-up of old rows) reads as recorded before classification; an empty
   client reads 'unknown client'. */
export const clientLabel = (r) => (r && r.client === 'legacy' ? 'recorded before classification' : (r && r.client) || 'unknown client')

/* Turn-level mark: machine-made prompts get a label; human and unknown get none. */
const PROMPT_KIND_LABELS = {
  agent_message: 'Agent message', continued: 'Continued-session summary', notification: 'System notification',
  command_output: 'Command output', hook: 'Hook output', nudge: 'Automated nudge',
}
export const promptMark = (kind) => PROMPT_KIND_LABELS[kind] || ''

const fmtMinutes = (s) => {
  const n = Math.max(0, Math.round(num(s)))
  return n >= 60 ? `${Math.floor(n / 60)}m` : `${n}s`
}

/* {label, warm, restart} for an active run, else null. `active` is {expires_in_s, recache_usd} from the API. */
export function activeInfo(r) {
  const a = r && r.active
  if (!a || typeof a !== 'object') return null
  return {
    label: 'Active',
    warm: `cache warm for ${fmtMinutes(a.expires_in_s)}`,
    restart: num(a.recache_usd) > 0 ? `restart would re-cache ≈ ${fmtUsd(a.recache_usd)}` : '',
  }
}

/* Runs filtered by origin id and/or active-only; '' / false mean no filter. */
export function filterRuns(runs, { activeOnly = false, origin = '' } = {}) {
  return arr(runs).filter((r) => (!activeOnly || (r && r.active)) && (!origin || (r && r.origin) === origin))
}

/* Active runs first (stable), used for the default 'Last active' sort. */
export function activeFirst(runs) {
  const list = arr(runs)
  return [...list.filter((r) => r && r.active), ...list.filter((r) => !(r && r.active))]
}

/* ── Timeline order (per viewer; the server applies it too) ─────────────────────────────────────────────── */
export const TIMELINE_ORDERS = [{ id: 'desc', label: 'Newest first' }, { id: 'asc', label: 'Oldest first' }]
const ORDER_KEY = 'cc.timelineOrder'
export const cleanOrder = (v) => (v === 'asc' ? 'asc' : 'desc')
export function loadOrder(storage) {
  try { return cleanOrder((storage || globalThis.localStorage).getItem(ORDER_KEY)) } catch { return 'desc' }
}
export function saveOrder(order, storage) {
  try { (storage || globalThis.localStorage).setItem(ORDER_KEY, cleanOrder(order)) } catch { /* no storage: the choice lasts for the page */ }
}

/* Time of an item for ordering; a missing/invalid timestamp is null and sorts after dated items in either order. */
const at = (v) => { const t = Date.parse(v || ''); return isNaN(t) ? null : t }
function byTime(list, time, order) {
  const sign = order === 'asc' ? 1 : -1
  return arr(list).map((x, i) => [x, i]).sort((a, b) => {
    const ta = at(time(a[0])), tb = at(time(b[0]))
    if (ta === null || tb === null) return (ta === null) - (tb === null) || a[1] - b[1]
    return (ta - tb) * sign || a[1] - b[1]
  }).map((p) => p[0])
}

/* Turns ordered by turn_seq (ties: incoming order) with each turn's events ordered by time. */
export function orderTurns(turns, order = 'desc') {
  const sign = order === 'asc' ? 1 : -1
  return arr(turns)
    .map((t, i) => [{ ...t, events: t && t.events ? byTime(t.events, (e) => e.time, order) : t && t.events }, i])
    .sort((a, b) => (num(a[0].turn_seq) - num(b[0].turn_seq)) * sign || a[1] - b[1])
    .map((p) => p[0])
}

/* overviewRows in either direction: each turn followed by the subagents it spawned, siblings in the same order. */
export function overviewRowsOrdered(turns, children, order = 'desc') {
  const kids = arr(children)
  const known = new Set(arr(turns).map((t) => num(t.turn_seq)))
  const byTurn = new Map()
  const orphans = []
  for (const c of kids) {
    const t = c.first_turn === null || c.first_turn === undefined ? null : num(c.first_turn)
    if (t === null || !known.has(t)) { orphans.push(c); continue }
    if (!byTurn.has(t)) byTurn.set(t, [])
    byTurn.get(t).push(c)
  }
  const sorted = (list) => byTime(list, (c) => c.started_at, order)
  const out = []
  for (const t of orderTurns(turns, order)) {
    out.push({ kind: 'turn', turn: t })
    for (const c of sorted(byTurn.get(num(t.turn_seq)) || [])) out.push({ kind: 'child', child: c })
  }
  for (const c of sorted(orphans)) out.push({ kind: 'child', child: c })
  return out
}
