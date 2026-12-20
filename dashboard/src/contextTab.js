/* Pure helpers for the run Context tab (no React). Tested with `npm test` (node --test).

   The payload is /api/runs/{id}/context (cc_analytics::context). Two units never mix: LLM tokens (what reached
   the model: sections A and E) and AQ content (AgentQila's own size estimate of the pieces it handled:
   sections B, C and D). */
import { num, arr, fmtTokens, fmtUsd } from './runsShared.js'
import { contextGauge } from './tokenKinds.js'

/* Source colours: the ones the Context page already used (no new colours). */
export const KIND_COLORS = { system: '#06b6d4', history: '#f59e0b', tool: '#10b981', mcp: '#22d3ee', rag: '#a855f7' }
export const kindColor = (kind) => KIND_COLORS[kind] || '#6b7280'

/* LLM token kinds: the Overview's cost-split colours. */
export const LLM_COLORS = { input: '#a855f7', cache_read: '#22d3ee', cache_write: '#f59e0b', output: '#10b981' }

export const CC_CONTENT = 'AQ content'
export const CC_CONTENT_NOTE = 'AQ content is AgentQila\'s own size estimate of the pieces it handled (system '
  + 'blocks, history messages, tool results), not LLM tokens. Telemetry stores no content hash: a piece is the same '
  + 'source, name and size.'
export const PARTIAL_NOTE = 'Some requests record only the pieces AQ had not seen before, so a request\'s telemetry '
  + 'can show less than the model received.'

/* "history", "tool · Bash", "MCP · github", "system" — `llm_call` pieces are the conversation history. */
export function kindLabel(kind, name = '') {
  if (kind === 'tool') return name ? `tool · ${name}` : 'tool'
  if (kind === 'mcp') return name ? `MCP · ${name}` : 'MCP'
  if (kind === 'response') return 'model reply'
  return kind || 'other'
}

/* A piece: kind label, plus the history role ("history (user)"). */
export function pieceLabel(p) {
  if (!p) return ''
  if (p.kind === 'history' && p.name) return `history (${p.name})`
  if (p.kind === 'system' || p.kind === 'tool' || p.kind === 'history') return kindLabel(p.kind, p.kind === 'tool' ? p.name : '')
  return kindLabel(p.kind, p.name)
}

/* A fill reading ({tokens, window, pct}) as a gauge (tokenKinds.contextGauge), or null. */
export const fillGauge = (f) => (f ? contextGauge({ tokens: f.tokens, window: f.window, pct: f.pct }) : null)

/* "96.8% · 967.9k / 1.00M" or "967.9k (window unknown)" or "—". */
export function fmtFill(f) {
  const g = fillGauge(f)
  if (!g) return '—'
  return g.pct != null ? `${g.pct}% · ${g.label}` : g.label
}

/* The total-input trend, at most `max` points: each bucket keeps its largest request, and a bucket holding a
   compaction or the peak keeps that request instead, so neither is lost. x = request number (1-based). */
export function trendPoints(series, max = 400, peakIndex = null) {
  const s = arr(series)
  const point = (p, i) => ({
    n: i + 1, total: num(p.total_input), pct: p.pct == null ? null : num(p.pct), compaction: !!p.compaction,
    peak: peakIndex === i,
  })
  if (s.length <= max) return s.map(point)
  const stride = Math.ceil(s.length / Math.max(1, max))
  const out = []
  for (let b = 0; b < s.length; b += stride) {
    let pick = b
    for (let i = b; i < Math.min(b + stride, s.length); i++) {
      if (i === peakIndex) { pick = i; break }
      if (s[i].compaction && !s[pick].compaction) pick = i
      else if (!!s[i].compaction === !!s[pick].compaction && num(s[i].total_input) > num(s[pick].total_input)) pick = i
    }
    out.push(point(s[pick], pick))
  }
  return out
}

/* The newest `n` requests, newest first, with the four LLM token kinds. */
export function recentRequests(series, n = 10) {
  return arr(series).map((p, i) => ({ ...p, n: i + 1 })).slice(-Math.max(0, num(n))).reverse()
}

/* Request picker options, newest first: "#973 · 60.9%". Requests without a request id cannot be picked. */
export function requestOptions(series, limit = 300) {
  return arr(series).map((p, i) => ({ p, n: i + 1 })).filter(({ p }) => p.request_id)
    .slice(-Math.max(0, num(limit))).reverse()
    .map(({ p, n }) => ({ value: p.request_id, label: `#${n} · ${p.pct != null ? `${p.pct}%` : fmtTokens(p.total_input)}${p.compaction ? ' · after compaction' : ''}` }))
}

/* Request number (1-based) of a request id in the series, or null. */
export function requestNumber(series, requestId) {
  const i = arr(series).findIndex((p) => p.request_id && p.request_id === requestId)
  return i < 0 ? null : i + 1
}

/* The savings the Overview shows (cc_runs over the run family): one source, with its $ estimate. */
export function savingsOf(run) {
  const r = run || {}
  return {
    tokens: num(r.total_compression_tokens_saved), added: num(r.total_compression_tokens_added),
    usd: r.total_compression_usd_saved == null ? null : num(r.total_compression_usd_saved),
    approx: num(r.total_compression_approx_requests),
  }
}

/* Strategy rows with labels; the share is of the strategies' own total (from trace packets). */
export function strategyRows(strategies, labels) {
  const l = labels || {}
  return arr(strategies).map((s) => ({ ...s, label: l[s.component] || s.component }))
}

/* Share-of-source bar segments (pct already computed by the core); empty shares are dropped. */
export function shareSegments(bySource) {
  return arr(bySource).filter((s) => num(s.content) > 0).map((s) => ({
    key: `${s.kind}/${s.name}`, label: kindLabel(s.kind, s.name), color: kindColor(s.kind), content: num(s.content),
    pct: num(s.pct), pieces: num(s.pieces),
  }))
}

/* "95.9%" or "—". */
export const fmtRate = (r) => (r == null ? '—' : `${Math.round(num(r) * 1000) / 10}%`)

/* "≈ $0.34" or "—". */
export const fmtApproxUsd = (v) => (v == null ? '—' : `≈ ${fmtUsd(v)}`)

/* Miss causes ({cause: n}) most frequent first. */
export function causeRows(causes) {
  return Object.entries(causes || {}).map(([cause, n]) => ({ cause, n: num(n) })).sort((a, b) => b.n - a.n || a.cause.localeCompare(b.cause))
}

/* Advisor findings of one rule (e.g. repeated_reads) and the rule's gap reason, from /api/runs/{id}/advisor. */
export function advisorRule(advisor, rule) {
  const a = advisor || {}
  return {
    findings: arr(a.findings).filter((f) => f && f.rule === rule),
    gap: (arr(a.gaps).find((g) => g && g.rule === rule) || {}).reason || '',
  }
}

/* "seen 61 requests ago" for a piece, or "". */
export const fmtAge = (p) => (p && p.age_requests != null ? `first sent ${num(p.age_requests)} request${num(p.age_requests) === 1 ? '' : 's'} ago` : '')
