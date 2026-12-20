// "What compression could touch" (Compression page), from GET /api/compression/scope only. The core sums the bytes and
// estimated tokens by part and by step; this file only labels, orders and formats them. Content-free: numbers and
// fixed names. Tokens are an estimate (4 bytes per token), not a provider count.

import { reachCount } from './honestLabels.js'

export const PART_INFO = {
  system: { label: 'System prompt', hint: 'The system prompt text.' },
  history: { label: 'Earlier messages', hint: 'Text of the messages before the latest turn.' },
  latest_turn: { label: 'Latest turn', hint: 'Text of the newest message.' },
  tool_results: { label: 'Tool results', hint: 'Output of tools, in the history and the latest turn.' },
  tools: { label: 'Tool schemas', hint: 'The tool definitions the client sends. The compiler never sees or changes them.' },
  tool_calls: { label: 'Tool call arguments', hint: 'What the model asked tools to run. Not compressed.' },
  images: { label: 'Images and attachments', hint: 'Encoded images and documents. Not compressed here.' },
  other: { label: 'Structure', hint: 'Keys, model name, settings and JSON punctuation around the content.' },
}
const ORDER = Object.keys(PART_INFO)

export function fmtBytes(n) {
  const v = Number(n) || 0
  if (v >= 1e6) return `${(v / 1e6).toFixed(1)} MB`
  if (v >= 1e3) return `${(v / 1e3).toFixed(1)} kB`
  return `${v} B`
}

const pct = (a, b) => (b > 0 ? Math.round((a / b) * 1000) / 10 : 0)

/** One row per part in a fixed order: bytes before and after, the share of the whole, the bar, and the part's scope. */
export function reachRows(data) {
  const parts = (data && data.parts) || {}
  const total = Number(data && data.total && data.total.bytes_before) || 0
  return ORDER.filter(id => parts[id]).map(id => {
    const p = parts[id]
    const before = Number(p.bytes_before) || 0
    const after = Number(p.bytes_after) || 0
    return {
      id, label: PART_INFO[id].label, hint: PART_INFO[id].hint, touchable: !!p.compiler_scope,
      before, after, tokens: Number(p.tokens_before) || 0, share: pct(before, total),
      savedPct: before > 0 ? pct(before - after, before) : 0, bar: Math.min(100, pct(before, total)),
    }
  })
}

/** The headline: how much of the request the compiler can act on at all. */
export function reachSummary(data) {
  if (!data || !data.requests) return null
  const cs = (data.compiler_scope && data.compiler_scope.bytes_before) || 0
  const un = (data.untouchable && data.untouchable.bytes_before) || 0
  const csAfter = (data.compiler_scope && data.compiler_scope.bytes_after) || 0
  return {
    requests: data.requests, touchableBytes: cs, untouchableBytes: un, share: pct(cs, cs + un),
    savedInScope: pct(cs - csAfter, cs), truncated: !!data.truncated,
    // 'N of M requests': the records cover N of the window's M LLM calls (older calls recorded no parts)
    coverage: data.window_requests ? reachCount(data.requests, data.window_requests) : '',
  }
}

/** Per-step rows: how many requests the step ran on, applied, was skipped, and the tokens it saved. */
export function stepRows(data) {
  return ((data && data.steps) || []).map(s => ({
    name: String(s.name || '').replace(/_/g, ' '), requests: Number(s.requests) || 0, applied: Number(s.applied) || 0,
    skipped: Number(s.skipped) || 0, saved: Number(s.saved_tokens) || 0,
  }))
}
