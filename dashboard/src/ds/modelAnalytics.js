// Cost > By model: pure helpers (shaping, sort, filter, share, compare, empty states, chart summaries). No React, no fetch.
// The server (GET /api/models/summary and /api/models/{model}/series) sends counts, costs and times; every figure it does not
// know arrives as null and is shown as a dash, never 0. Anything computed here is arithmetic on those numbers or wording.

import { fmtMoney } from './format.js'

export const DASH = '—'
export const RANGE_IDS = ['24h', '7d', '30d']
export const MAX_COMPARE = 4
export const MIN_SAMPLES = 20  // a p95 from fewer samples is withheld by the server (null) and shown as a dash with "n < 20"
export const MIN_COMPARE = 2
export const OTHER = '__other'

// Categorical slots (dataviz skill, dark steps: the dashboard has one dark surface). Models past the eighth, and "Other", are grey.
// Each slot is a CSS variable (styles/globals.css defines it, with a light override) with the hex as the fallback.
export const SLOTS = ['#3987e5', '#d95926', '#199e70', '#c98500', '#d55181', '#008300', '#9085e9', '#e66767']
export const OTHER_COLOR = '#8a8f98'
export const slotVar = (i) => `var(--mv-s${i + 1}, ${SLOTS[i]})`
export const OTHER_VAR = `var(--mv-other, ${OTHER_COLOR})`

const fin = (x) => typeof x === 'number' && Number.isFinite(x)
const arr = (v) => (Array.isArray(v) ? v : [])

// ---- formatting ------------------------------------------------------------------------------------------------------

export function fmtUsd(v, digits) {
  if (!fin(v)) return DASH
  const d = digits != null ? digits : v === 0 ? 2 : Math.abs(v) < 0.01 ? 4 : Math.abs(v) < 1 ? 3 : 2
  return fmtMoney(v, { digits: d })   // a per-model unit price needs the finer digits
}
export function fmtTokens(v) {
  if (!fin(v)) return DASH
  return v >= 1e9 ? `${(v / 1e9).toFixed(1)}B` : v >= 1e6 ? `${(v / 1e6).toFixed(1)}M` : v >= 1e3 ? `${(v / 1e3).toFixed(v >= 1e5 ? 0 : 1)}K` : String(Math.round(v))
}
export const fmtInt = (v) => (fin(v) ? Math.round(v).toLocaleString('en-US') : DASH)
export function fmtMs(v) {
  if (!fin(v)) return DASH
  return v >= 60000 ? `${(v / 60000).toFixed(1)}min` : v >= 1000 ? `${(v / 1000).toFixed(v >= 10000 ? 0 : 1)}s` : `${Math.round(v)}ms`
}
export const fmtPct = (v, digits = 0) => (fin(v) ? `${(v * 100).toFixed(v > 0 && v < 0.005 && digits === 0 ? 1 : digits)}%` : DASH)
export const fmtRate = (v) => (fin(v) ? `${v >= 100 ? Math.round(v) : v.toFixed(1)}/s` : DASH)

// ---- colours: one per model, the same in every chart ---------------------------------------------------------------

/** {model: colour} for the eight models with the most calls, in alphabetical slot order (a model keeps its colour while the set
 *  of top models is unchanged); every other model is absent (the charts draw it as grey "Other"). */
export function colorMap(rows) {
  const top = arr(rows).slice().sort((a, b) => (b.calls || 0) - (a.calls || 0) || String(a.model).localeCompare(String(b.model))).slice(0, SLOTS.length)
  const names = top.map((r) => r.model).sort((a, b) => String(a).localeCompare(String(b)))
  return Object.fromEntries(names.map((m, i) => [m, slotVar(i)]))
}
export const colorOf = (map, model) => (model === OTHER ? OTHER_VAR : (map && map[model]) || OTHER_VAR)
export const modelName = (m) => (m === OTHER ? 'Other models' : m ? m : 'unknown model')

// ---- the table ---------------------------------------------------------------------------------------------------------

const STATE_NOTE = {
  unpriced: 'This model is not in the price table, so its calls are counted but carry no cost (never the default price).',
  partly_unpriced: 'Some calls of this model have no price in the table: the spend counts only the priced ones.',
}

function spendCell(r) {
  if (r.price_state === 'unpriced') return { text: 'unpriced', flag: 'unpriced', title: STATE_NOTE.unpriced }
  const base = fmtUsd(r.cost, 2)
  if (r.price_state === 'partly_unpriced') {
    return { text: `${r.cost_approximate ? '≈' : ''}${base}`, flag: 'partly', note: `${r.unpriced_requests} of ${r.calls} calls unpriced`, title: STATE_NOTE.partly_unpriced }
  }
  if (r.cost_approximate) return { text: `≈${base}`, flag: 'est', note: 'est.', title: 'Estimated: some calls were recorded before the 1-hour cache split, so the cache write price is approximate.' }
  return { text: base, flag: null, title: '' }
}

function speedCell(r) {
  if (!fin(r.tokens_per_s)) return { text: DASH, basis: '', title: 'No timed call carried both output tokens and a time.' }
  if (r.tokens_per_s_basis === 'measured') return { text: fmtRate(r.tokens_per_s), basis: 'measured', title: `Median of ${r.tokens_per_s_samples} calls with measured generation time.` }
  return { text: fmtRate(r.tokens_per_s), basis: 'estimated', title: 'Estimated: output tokens divided by the whole call latency (this includes the wait for the first token).' }
}

function ttftCell(r) {
  if (!fin(r.ttft_p50_ms)) return { text: DASH, basis: '', title: 'The proxy recorded no time to first token for this model in the window.' }
  return { text: fmtMs(r.ttft_p50_ms), basis: 'measured', title: `Median of ${r.ttft_samples} calls (p95 ${fmtMs(r.ttft_p95_ms)}), measured at the proxy.` }
}

export function failureCell(r) {
  if (!fin(r.failure_rate)) return { text: DASH, title: 'No call of this model recorded how its stream ended.' }
  return { text: fmtPct(r.failure_rate, 1), title: `${r.failed_calls} of ${r.completion_known} calls ended incomplete or failed. HTTP errors excluded (they have no usage row), and calls the proxy blocked or the client dropped are not counted.` }
}

/** One display row per model of the summary: strings for the cells and the numbers the sort uses. */
export function tableRows(summary) {
  return arr(summary && summary.models).map((r, i) => ({
    key: `${r.model || 'unknown'}#${i}`,
    model: r.model || '',
    name: modelName(r.model),
    provider: r.provider || '', family: r.family || '',
    providerText: r.provider ? (r.family ? `${r.provider} · ${r.family}` : r.provider) : DASH,
    calls: fmtInt(r.calls), share: fmtPct(r.call_share, 1),
    spend: spendCell(r), spendShare: fmtPct(r.spend_share, 1),
    inTok: fmtTokens(r.input_tokens), outTok: fmtTokens(r.output_tokens), crTok: fmtTokens(r.cache_read_tokens), cwTok: fmtTokens(r.cache_write_tokens),
    hit: fmtPct(r.cache_hit_rate), saved: fmtUsd(r.cache_savings, 2),
    avgMs: fmtMs(r.avg_ms), p95: fmtMs(r.p95_ms), p95Title: r.p95_ms == null && r.p95_note ? `${r.p95_note}: a p95 needs ${MIN_SAMPLES} or more timed calls (this model has ${r.timed_requests || 0}).` : '',
    ttft: ttftCell(r), speed: speedCell(r),
    thinking: fin(r.thinking_share) ? fmtPct(r.thinking_share) : DASH, tool: fin(r.tool_share) ? fmtPct(r.tool_share) : DASH,
    failure: failureCell(r),
    clients: fin(r.clients) ? String(r.clients) : DASH, clientNames: arr(r.client_names).map((c) => c || '(unknown)').join(', '),
    runs: fmtInt(r.runs),
    unpriced: r.price_state === 'unpriced', partlyUnpriced: r.price_state === 'partly_unpriced', notInTable: r.price_in_table === false,
    raw: r,
    sort: {
      provider: `${r.provider || ''} ${r.family || ''}`.trim().toLowerCase() || null, model: String(r.model || '').toLowerCase(),
      calls: r.calls, spend: r.price_state === 'unpriced' ? null : r.cost, inTok: r.input_tokens, outTok: r.output_tokens,
      crTok: r.cache_read_tokens, cwTok: r.cache_write_tokens, hit: r.cache_hit_rate, saved: r.cache_savings,
      avgMs: r.avg_ms, p95: r.p95_ms, ttft: r.ttft_p50_ms, speed: r.tokens_per_s, thinking: r.thinking_share, tool: r.tool_share,
      failure: r.failure_rate, clients: r.clients, runs: r.runs,
    },
  }))
}

export const COLUMNS = [
  { id: 'provider', label: 'Provider · family', align: 'left' },
  { id: 'model', label: 'Model', align: 'left' },
  { id: 'calls', label: 'Calls', align: 'right', hint: 'calls in the window, and their share of all calls' },
  { id: 'spend', label: 'Spend', align: 'right', hint: 'priced by the table; est. when some calls are approximate; unpriced models carry no cost' },
  { id: 'inTok', label: 'Tokens in', align: 'right', hint: 'uncached input tokens' },
  { id: 'outTok', label: 'Tokens out', align: 'right' },
  { id: 'crTok', label: 'Cache read', align: 'right', hint: 'input tokens served from the prompt cache' },
  { id: 'cwTok', label: 'Cache write', align: 'right', hint: 'input tokens written to the prompt cache' },
  { id: 'hit', label: 'Cache hit', align: 'right', hint: 'cache read tokens as a share of all input tokens' },
  { id: 'saved', label: 'Saved by cache', align: 'right', hint: 'what the same calls would have cost with no cache, minus the actual cost' },
  { id: 'avgMs', label: 'Avg latency', align: 'right' },
  { id: 'p95', label: 'p95 latency', align: 'right' },
  { id: 'ttft', label: 'Time to first token', align: 'right', hint: 'median, measured at the proxy' },
  { id: 'speed', label: 'Output tokens/s', align: 'right', hint: 'measured from block timing when recorded, else estimated from the call latency' },
  { id: 'thinking', label: 'Thinking', align: 'right', hint: 'share of output tokens spent thinking (calls with a recorded split)' },
  { id: 'tool', label: 'Tool calls', align: 'right', hint: 'share of output tokens that were tool requests (calls with a recorded split)' },
  { id: 'failure', label: 'Failure rate', align: 'right', hint: 'streams that ended incomplete or failed, among calls that recorded an ending; HTTP errors excluded' },
  { id: 'clients', label: 'Clients', align: 'right' },
  { id: 'runs', label: 'Runs', align: 'right' },
]

/** Sorted copy. An unknown value (null) is always last, in either direction; ties keep the model-name order. */
export function sortRows(rows, key, dir = 'desc') {
  const d = dir === 'asc' ? 1 : -1
  const val = (r) => (r.sort ? r.sort[key] : undefined)
  const isNum = (v) => fin(v)
  return arr(rows).slice().sort((a, b) => {
    const x = val(a), y = val(b)
    const xn = x == null || (typeof x === 'number' && !fin(x)), yn = y == null || (typeof y === 'number' && !fin(y))
    if (xn !== yn) return xn ? 1 : -1
    if (!xn) {
      const c = isNum(x) && isNum(y) ? x - y : String(x).localeCompare(String(y))
      if (c !== 0) return c * d
    }
    return String(a.model).localeCompare(String(b.model))
  })
}

export const nextSort = (cur, id) => (cur.key === id ? { key: id, dir: cur.dir === 'desc' ? 'asc' : 'desc' } : { key: id, dir: id === 'model' || id === 'provider' ? 'asc' : 'desc' })
export const ariaSort = (cur, id) => (cur.key === id ? (cur.dir === 'asc' ? 'ascending' : 'descending') : 'none')

export const providersOf = (rows) => [...new Set(arr(rows).map((r) => r.provider).filter(Boolean))].sort()

/** Rows whose model, provider or family contains every word of `query`, and (when set) whose provider is `provider`. */
export function filterRows(rows, { query = '', provider = '' } = {}) {
  const words = String(query).toLowerCase().split(/\s+/).filter(Boolean)
  return arr(rows).filter((r) => {
    if (provider && r.provider !== provider) return false
    const hay = `${r.model} ${r.provider} ${r.family}`.toLowerCase()
    return words.every((w) => hay.includes(w))
  })
}

// ---- summary tiles -----------------------------------------------------------------------------------------------------

export function summaryTiles(summary) {
  const rows = arr(summary && summary.models)
  const t = (summary && summary.totals) || {}
  const calls = rows.reduce((s, r) => s + (r.calls || 0), 0)
  const unpriced = rows.filter((r) => r.price_state === 'unpriced' || r.price_state === 'partly_unpriced')
  const byCost = rows.filter((r) => r.price_state !== 'unpriced' && fin(r.cost)).sort((a, b) => b.cost - a.cost)[0]
  const slow = rows.filter((r) => fin(r.p95_ms)).sort((a, b) => b.p95_ms - a.p95_ms)[0]
  const fewTimed = rows.length > 0 && !slow && rows.some((r) => r.p95_note)
  return [
    { id: 'models', label: 'Models in use', value: String(rows.length), sub: `${fmtInt(calls)} calls` },
    { id: 'spend', label: 'Spent', value: `${t.cost_approximate ? '≈' : ''}${fmtUsd(t.cost, 2)}`, sub: unpriced.length ? `${t.unpriced_requests || 0} calls unpriced` : 'all calls priced' },
    { id: 'top', label: 'Costliest model', value: byCost ? byCost.model : DASH, sub: byCost && fin(byCost.spend_share) ? `${fmtPct(byCost.spend_share, 0)} of spend` : 'no priced calls', small: true },
    { id: 'cache', label: 'Cache hit rate', value: fmtPct(t.cache_hit_rate), sub: fin(t.cache_savings) ? `${fmtUsd(t.cache_savings, 2)} saved` : '' },
    { id: 'slow', label: 'Slowest p95', value: slow ? fmtMs(slow.p95_ms) : DASH, sub: slow ? slow.model : fewTimed ? `n < ${MIN_SAMPLES} calls for every model` : 'no timed calls', small: false },
  ]
}

// ---- comparison strip (2 to 4 models) ---------------------------------------------------------------------------------

export function toggleCompare(selected, model) {
  const cur = arr(selected)
  if (cur.includes(model)) return cur.filter((m) => m !== model)
  return cur.length >= MAX_COMPARE ? cur : [...cur, model]
}

export const comparePrompt = (n) => (n >= MIN_COMPARE ? '' : n === 0 ? `Select ${MIN_COMPARE} to ${MAX_COMPARE} models in the table to compare them.` : `Select ${MIN_COMPARE - n} more model${MIN_COMPARE - n === 1 ? '' : 's'} to compare (up to ${MAX_COMPARE}).`)

const costPer1kOut = (r) => (r.price_state === 'unpriced' || !fin(r.cost) || !(r.output_tokens > 0) ? null : (r.cost / r.output_tokens) * 1000)

/** Metrics for the strip: per metric one value per selected model; `best` marks the lowest (or highest) known one. */
export function compareModels(rows, selected) {
  const picked = arr(selected).map((m) => arr(rows).find((r) => r.model === m)).filter(Boolean)
  const defs = [
    { id: 'cost1k', label: 'Spend per 1k output tokens', note: 'all token costs of the calls divided by output tokens: a comparison of price per answer size, not of the output price', best: 'low', get: costPer1kOut, fmt: (v) => fmtUsd(v, 4) },
    { id: 'p95', label: 'p95 latency', best: 'low', get: (r) => r.p95_ms, fmt: fmtMs },
    { id: 'hit', label: 'Cache hit rate', best: 'high', get: (r) => r.cache_hit_rate, fmt: (v) => fmtPct(v) },
    { id: 'fail', label: 'Failure rate', best: 'low', get: (r) => r.failure_rate, fmt: (v) => fmtPct(v, 1) },
  ]
  return defs.map((d) => {
    const vals = picked.map((r) => ({ model: r.model, value: d.get(r) }))
    const known = vals.filter((v) => fin(v.value))
    const bestV = known.length > 1 ? (d.best === 'low' ? Math.min(...known.map((v) => v.value)) : Math.max(...known.map((v) => v.value))) : null
    return {
      id: d.id, label: d.label, note: d.note || '', better: d.best === 'low' ? 'lower is better' : 'higher is better',
      values: vals.map((v) => ({ model: v.model, value: v.value, text: d.fmt(v.value), best: bestV != null && v.value === bestV && known.some((k) => k.value !== bestV) })),
    }
  })
}

// ---- chart data --------------------------------------------------------------------------------------------------------

const bucketLabel = (t, bucketS) => {
  const d = new Date(t)
  return bucketS >= 86400 ? d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' })
    : `${d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' })} ${String(d.getUTCHours()).padStart(2, '0')}:00 UTC`
}
export { bucketLabel }

/** Stacked spend per bucket: keys = the drawn models (+ Other when any), points with a value per key or null (no call: a gap,
 *  never a zero). `total` is the sum of the known values of the bucket. */
export function spendStack(summary) {
  const s = (summary && summary.series) || {}
  const pts = arr(s.points)
  const keys = [...arr(s.top)]
  const hasOther = pts.some((p) => p.spend && fin(p.spend[OTHER]))
  if (hasOther) keys.push(OTHER)
  const bucketS = (summary && summary.bucket_s) || 3600
  const points = pts.map((p) => {
    const values = Object.fromEntries(keys.map((k) => [k, p.spend && fin(p.spend[k]) ? p.spend[k] : null]))
    const known = keys.map((k) => values[k]).filter(fin)
    return { t: p.t, label: bucketLabel(p.t, bucketS), values, total: known.length ? known.reduce((a, b) => a + b, 0) : null, calls: p.calls || {} }
  })
  return { keys, points, hasData: points.some((p) => p.total != null) }
}

/** p95 latency per bucket for each drawn model (null where it had no timed call). */
export function latencyLines(summary) {
  const s = (summary && summary.series) || {}
  const keys = arr(s.top)
  const bucketS = (summary && summary.bucket_s) || 3600
  const points = arr(s.points).map((p) => ({ t: p.t, label: bucketLabel(p.t, bucketS), values: Object.fromEntries(keys.map((k) => [k, p.p95_ms && fin(p.p95_ms[k]) ? p.p95_ms[k] : null])) }))
  return { keys, points, hasData: points.some((p) => keys.some((k) => p.values[k] != null)) }
}

/** Slices for the share chart: by 'spend' (priced models only: an unpriced model has no spend to share) or by 'calls'; models
 *  without a colour and the smallest fold into one Other slice. */
export function shareSlices(rows, by, colors) {
  const list = arr(rows)
  const value = (r) => (by === 'calls' ? r.calls : r.price_state === 'unpriced' ? null : r.cost)
  const known = list.map((r) => ({ model: r.model, value: value(r) })).filter((s) => fin(s.value) && s.value > 0)
  const total = known.reduce((a, s) => a + s.value, 0)
  if (!total) return { slices: [], total: 0, unpricedModels: list.filter((r) => r.price_state === 'unpriced').map((r) => r.model) }
  const kept = known.filter((s) => colors && colors[s.model]).sort((a, b) => b.value - a.value)
  const rest = known.filter((s) => !(colors && colors[s.model])).reduce((a, s) => a + s.value, 0)
  const slices = [...kept, ...(rest > 0 ? [{ model: OTHER, value: rest }] : [])].map((s) => ({ ...s, share: s.value / total }))
  return { slices, total, unpricedModels: by === 'calls' ? [] : list.filter((r) => r.price_state === 'unpriced').map((r) => r.model) }
}

/** Per-model detail series: one chart per measure (never two scales on one chart). */
export function detailSeries(detail) {
  const bucketS = (detail && detail.bucket_s) || 3600
  const points = arr(detail && detail.points).map((p) => ({ ...p, label: bucketLabel(p.t, bucketS) }))
  const has = (k) => points.some((p) => fin(p[k]) && (k !== 'calls' || p.calls > 0))
  return {
    points,
    spend: { hasData: points.some((p) => fin(p.cost)) },
    calls: { hasData: points.some((p) => p.calls > 0) },
    latency: { hasData: has('p50_ms') || has('p95_ms') },
    cache: { hasData: has('cache_hit') },
  }
}

export function histogramLabel(b) {
  const f = (ms) => (ms >= 1000 ? `${ms / 1000}s` : `${ms}ms`)
  return b.to_ms == null ? `over ${f(b.from_ms)}` : b.from_ms === 0 ? `under ${f(b.to_ms)}` : `${f(b.from_ms)} to ${f(b.to_ms)}`
}

/** Context use of a model against its window: a gauge only when the window is known, never a guessed one. */
export function contextGauge(ctx) {
  if (!ctx) return { state: 'none', text: 'No calls with input tokens in this window.' }
  if (!fin(ctx.window)) return { state: 'no_window', text: `Largest request ${fmtTokens(ctx.max_tokens)} input tokens; this model's context window is not known, so there is no gauge.`, p95: ctx.p95_tokens, max: ctx.max_tokens }
  if (!fin(ctx.p95_tokens) && ctx.p95_note) return { state: 'few', window: ctx.window, max: ctx.max_tokens, maxPct: ctx.max_pct, text: `p95 request: — (${ctx.p95_note}); largest ${fmtTokens(ctx.max_tokens)} of ${fmtTokens(ctx.window)} (${fmtPct(ctx.max_pct, 1)}).` }
  if (!fin(ctx.p95_tokens)) return { state: 'none', text: 'No calls with input tokens in this window.' }
  return {
    state: 'ok', window: ctx.window, p95: ctx.p95_tokens, max: ctx.max_tokens, avg: ctx.avg_tokens, p95Pct: ctx.p95_pct, maxPct: ctx.max_pct,
    text: `p95 request ${fmtTokens(ctx.p95_tokens)} of ${fmtTokens(ctx.window)} (${fmtPct(ctx.p95_pct, 1)}); largest ${fmtTokens(ctx.max_tokens)} (${fmtPct(ctx.max_pct, 1)}).`,
  }
}

// ---- empty states and chart summaries ----------------------------------------------------------------------------------

export const RANGE_WORDS = { '24h': 'the last 24 hours', '7d': 'the last 7 days', '30d': 'the last 30 days' }

/** {title, reason} for a chart or table with nothing to draw. `kind`: 'calls' (no call at all), 'timing' (calls, none timed),
 *  'cost' (calls, none priced), 'tools' (no tool decisions). */
export function emptyState(kind, { range = '24h', filtered = false } = {}) {
  const w = RANGE_WORDS[range] || 'this window'
  if (kind === 'timing') return { title: 'No data in this window', reason: `No call in ${w} recorded a latency, so there is nothing to draw.` }
  if (kind === 'cost') return { title: 'No data in this window', reason: `No call in ${w} has a price in the table, so no spend can be drawn.` }
  if (kind === 'tools') return { title: 'No data in this window', reason: `No tool call was recorded for this model in ${w} (tool decisions may be off on this install).` }
  if (kind === 'cache') return { title: 'No data in this window', reason: `No call in ${w} has input tokens, so there is no cache hit rate.` }
  return { title: 'No data in this window', reason: filtered ? `The selected clients made no model calls in ${w}.` : `No model calls were recorded in ${w}.` }
}

export function chartSummary(kind, data, ctx = {}) {
  const w = RANGE_WORDS[ctx.range] || 'this window'
  if (kind === 'spend') {
    if (!data || !data.hasData) return `Spend per model over ${w}: no data.`
    const per = Object.fromEntries(data.keys.map((k) => [k, data.points.reduce((s, p) => s + (p.values[k] || 0), 0)]))
    const top = Object.entries(per).sort((a, b) => b[1] - a[1])[0]
    const total = Object.values(per).reduce((a, b) => a + b, 0)
    return `Stacked columns of spend in dollars per time bucket over ${w}, ${data.keys.length} series. Total ${fmtUsd(total, 2)}; the largest is ${modelName(top[0])} at ${fmtUsd(top[1], 2)}.`
  }
  if (kind === 'share') {
    if (!data || !data.slices.length) return `Share by model over ${w}: no data.`
    return `Share of ${ctx.by === 'calls' ? 'calls' : 'spend'} by model over ${w}: ${data.slices.map((s) => `${modelName(s.model)} ${fmtPct(s.share, 0)}`).join(', ')}.`
  }
  if (kind === 'latency') {
    if (!data || !data.hasData) return `p95 latency per model over ${w}: no data.`
    const all = data.keys.map((k) => ({ k, vals: data.points.map((p) => p.values[k]).filter(fin) })).filter((x) => x.vals.length)
    const worst = all.map((x) => ({ k: x.k, v: Math.max(...x.vals) })).sort((a, b) => b.v - a.v)[0]
    return `Lines of p95 latency in seconds per time bucket over ${w}, ${all.length} models. The highest point is ${modelName(worst.k)} at ${fmtMs(worst.v)}.`
  }
  if (kind === 'hist') {
    const total = arr(data).reduce((s, b) => s + b.calls, 0)
    if (!total) return `Latency distribution over ${w}: no data.`
    const mode = arr(data).slice().sort((a, b) => b.calls - a.calls)[0]
    return `Histogram of ${fmtInt(total)} call latencies over ${w}. The most common range is ${histogramLabel(mode)} with ${fmtInt(mode.calls)} calls.`
  }
  if (kind === 'series') {
    const pts = arr(data).filter((p) => fin(p[ctx.field]))
    if (!pts.length) return `${ctx.label} over ${w}: no data.`
    const vals = pts.map((p) => p[ctx.field])
    return `${ctx.label} per time bucket over ${w}: from ${ctx.fmt(Math.min(...vals))} to ${ctx.fmt(Math.max(...vals))}, latest ${ctx.fmt(vals[vals.length - 1])}.`
  }
  if (kind === 'bars') {
    if (!arr(data).length) return `${ctx.label}: no data.`
    return `${ctx.label}: ${arr(data).slice(0, 4).map((r) => `${r.label} ${ctx.fmt(r.value)}`).join(', ')}.`
  }
  return ''
}

// ---- URLs --------------------------------------------------------------------------------------------------------------

export const normRange = (v) => (RANGE_IDS.includes(v) ? v : '24h')
export const summaryUrl = (range, clientsQ) => `/api/models/summary?range=${normRange(range)}${clientsQ ? `&clients=${encodeURIComponent(clientsQ)}` : ''}`
export const seriesUrl = (model, range, clientsQ) => `/api/models/${String(model).split('/').map(encodeURIComponent).join('/')}/series?range=${normRange(range)}${clientsQ ? `&clients=${encodeURIComponent(clientsQ)}` : ''}`
/** A model id the server accepts in the path (the same pattern as the route); otherwise the detail is not requested. */
export const MODEL_ID = /^[A-Za-z0-9_.:/@+-]{1,128}$/
export const detailable = (model) => MODEL_ID.test(String(model || ''))
