/* LLM token kinds and AQ compression figures, kept apart (no React). Tested with `npm test` (node --test).

   The four LLM token kinds: uncached input, cache read, cache write (5m / 1h; cache_write already holds the 1h
   part), output. "Total input (incl. cache)" = input + cache read + cache write and is never added to output.
   AQ compression figures (content before -> after AQ, from cc_spans / telemetry) are AQ's own size estimates of
   tool content, not LLM tokens, and carry their own labels. */
import { num, arr, fmtTokens, fmtUsd } from './runsShared.js'

const pos = (v) => Math.max(0, num(v))

/* The kinds of a usage-like object. prefix '' reads input_tokens, cache_read_tokens, ...; 'llm_' reads the
   llm_input_tokens, ... fields of /api/agent-analytics runs and totals. */
export function llmKinds(o, prefix = '') {
  const g = (k) => pos(o && o[prefix + k])
  const input = g('input_tokens')
  const cacheRead = g('cache_read_tokens')
  const cacheWrite = g('cache_write_tokens')
  const cacheWrite1h = Math.min(g('cache_write_1h_tokens'), cacheWrite)
  return {
    input, cacheRead, cacheWrite, cacheWrite1h, cacheWrite5m: cacheWrite - cacheWrite1h,
    output: g('output_tokens'), totalInput: input + cacheRead + cacheWrite,
  }
}

/* Total input (incl. cache) of a usage row: never adds the 1h part twice, never adds output. */
export const totalInput = (o, prefix = '') => llmKinds(o, prefix).totalInput

/* Whether an object carries recorded LLM usage under `prefix` (null fields = no usage recorded). */
export const hasKinds = (o, prefix = '') => !!o && o[prefix + 'input_tokens'] != null

/* One line: "uncached in 1.2k · cache read 90.0k · cache write 3.0k (5m 2.0k / 1h 1.0k) · out 450 · total in 94.2k" */
export function fmtKindsLine(o, prefix = '') {
  const k = llmKinds(o, prefix)
  const write = k.cacheWrite1h > 0
    ? `cache write ${fmtTokens(k.cacheWrite)} (5m ${fmtTokens(k.cacheWrite5m)} / 1h ${fmtTokens(k.cacheWrite1h)})`
    : `cache write ${fmtTokens(k.cacheWrite)}`
  return `uncached in ${fmtTokens(k.input)} · cache read ${fmtTokens(k.cacheRead)} · ${write} · ` +
    `out ${fmtTokens(k.output)} · total in ${fmtTokens(k.totalInput)}`
}

/* Rows for a per-kind breakdown: [{key, label, tokens, usd}] (usd null when the object has no cost fields). */
export function kindRows(o, prefix = '') {
  const k = llmKinds(o, prefix)
  const usd = (f) => (o && o[prefix + f] != null ? num(o[prefix + f]) : null)
  return [
    { key: 'input', label: 'Uncached input', tokens: k.input, usd: usd('cost_input') },
    { key: 'cache_read', label: 'Cache read', tokens: k.cacheRead, usd: usd('cost_cache_read') },
    { key: 'cache_write', label: k.cacheWrite1h > 0 ? `Cache write (5m ${fmtTokens(k.cacheWrite5m)} / 1h ${fmtTokens(k.cacheWrite1h)})` : 'Cache write',
      tokens: k.cacheWrite, usd: usd('cost_cache_write') },
    { key: 'output', label: 'Output', tokens: k.output, usd: usd('cost_output') },
  ]
}

/* AQ compression content sizes ("content before -> after AQ"), never LLM tokens. */
export function fmtContent(before, after) {
  return `${fmtTokens(before)} → ${fmtTokens(after)}`
}

/* Content-size fields of an /api/agent-analytics run or totals (new names, falling back to the old ones). */
export function contentOf(o) {
  const before = pos(o && (o.content_before_cc_tokens ?? o.input_tokens))
  const after = pos(o && (o.content_after_cc_tokens ?? o.output_tokens))
  const saved = Math.max(0, before - after)
  return { before, after, saved, pct: before > 0 ? Math.round(saved / before * 100) : 0 }
}

/* The one AQ compression $ estimate: compression_usd_saved, or null when no request carries it. */
export const compressionUsd = (o) => (o && o.compression_usd_saved != null ? num(o.compression_usd_saved) : null)
export const fmtCompressionUsd = (o) => {
  const v = compressionUsd(o)
  return v == null ? '—' : `≈ ${fmtUsd(v)}`
}
export const COMPRESSION_USD_NOTE = 'Estimate: tokens AQ removed × each request\'s blended input price (what that request paid per input token, cache included).'
export const LEGACY_STEP_USD_NOTE = 'Steps recorded before the blended-price estimate was added carry no $ estimate (counted as $0).'
export const CONTENT_NOTE = 'AgentQila\'s own size estimate of the content it handled (before → after compression), not LLM tokens.'
export const LEGACY_1H_NOTE = 'Calls recorded before the 1-hour cache split was stored price all cache writes at the 5-minute rate (1.25× input).'

/* Agents ranked by real LLM cost (top `limit`): [{agent, runs, cost, totalInput, output}]. Runs without usage
   count as $0 and add no tokens. */
export function agentsByCost(runs, limit = 6) {
  const by = {}
  for (const r of arr(runs)) {
    const a = (r && r.agent_id) || 'unknown'
    const x = by[a] || (by[a] = { agent: a, runs: 0, cost: 0, totalInput: 0, output: 0 })
    const k = llmKinds(r, 'llm_')
    x.runs += 1
    x.cost += num(r && r.llm_cost)
    x.totalInput += k.totalInput
    x.output += k.output
  }
  return Object.values(by).sort((p, q) => (q.cost - p.cost) || p.agent.localeCompare(q.agent)).slice(0, Math.max(0, num(limit)))
}

/* Context gauge from /api/context-analytics llm_context ({tokens, window, pct}): null without a call; a known
   window gives pct and a bar width capped at 100; an unknown window gives the number only (pct null). */
export function contextGauge(ctx) {
  if (!ctx || ctx.tokens == null) return null
  const tokens = pos(ctx.tokens)
  const window = ctx.window != null && num(ctx.window) > 0 ? num(ctx.window) : null
  const pct = window ? (ctx.pct != null ? num(ctx.pct) : Math.round(tokens / window * 1000) / 10) : null
  return {
    tokens, window, pct, bar: pct == null ? 0 : Math.min(100, pct), over: window != null && tokens > window,
    label: window ? `${fmtTokens(tokens)} / ${fmtTokens(window)}` : `${fmtTokens(tokens)} (window unknown)`,
  }
}
