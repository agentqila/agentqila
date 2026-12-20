/* Thinking, answering and tool-request time (pure, no React). Every figure and its basis come from the Rust core;
   this file only words and formats them. Honesty contract: an estimate always says "est." and what it was estimated
   from; a measurement says "measured at the proxy"; no basis (or an older core that sends nothing) is "—", never 0
   and never a guess. Cells stay short; the full basis text lives in one header help control per table and in the
   per-call calculation panel. */

import { clientsParam, clientTitle, readUsage, usageView } from './clientFilter.js'

export const NONE = '—'
export const ESTIMATE_TITLE = "estimated from thinking tokens ÷ this model's output speed"
export const MEASURED = 'measured at the proxy'
export const DEFAULT_SPEED = "uses the model's default speed (no measured speed yet)"
export const MIXED = 'partly estimated'
export const FELL_BACK = 'client filter unavailable, showing all clients'

// Plan Decision 13: each part is estimated from its own output tokens.
const TOKENS = { thinking: 'thinking tokens', answer: 'text tokens', toolRequest: 'tool-use tokens' }
const PART_NAME = { thinking: 'thinking', answer: 'answering', toolRequest: 'tool request' }

const num = v => typeof v === 'number' && Number.isFinite(v) && v >= 0

/** 850ms | 1.5s | 1.5min; "—" for anything that is not a non-negative number. */
export function formatDuration(ms) {
  if (!num(ms)) return NONE
  if (ms < 1000) return `${Math.round(ms)}ms`
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`
  return `${(ms / 60_000).toFixed(1)}min`
}

/** The same value as words, for screen readers. */
export function spokenDuration(ms) {
  if (!num(ms)) return 'not available'
  if (ms < 1000) return `${Math.round(ms)} milliseconds`
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} seconds`
  return `${(ms / 60_000).toFixed(1)} minutes`
}

/** "estimated from <part's> tokens ÷ this model's output speed". */
export function estimateTitle(part) {
  return `estimated from ${TOKENS[part] || TOKENS.thinking} ÷ this model's output speed`
}

/** How the output speed behind an estimate was obtained; '' when the server did not say. */
export function speedNote(speedBasis, samples) {
  if (speedBasis === 'default') return DEFAULT_SPEED
  if (speedBasis === 'measured_median') {
    const n = num(samples) ? Math.round(samples) : 0
    return `from ${n} timed call${n === 1 ? '' : 's'}`
  }
  return ''
}

/** A short visible speed hint under an estimated cell: "default speed" | "speed from N timed calls" | ''. */
export function speedShort(basis, speedBasis, samples) {
  if (basis !== 'estimated' && basis !== 'mixed') return ''
  if (speedBasis === 'default') return 'default speed'
  if (speedBasis === 'measured_median') return `speed ${speedNote(speedBasis, samples)}`
  return ''
}

const join = (...parts) => parts.filter(Boolean).join('; ')
const known = (ms, basis) => num(ms) && (basis === 'measured' || basis === 'estimated' || basis === 'mixed')

/** One short cell: { text, sr, estimated }. `estimated` drives the dotted underline. */
export function timeCell(ms, basis) {
  if (!known(ms, basis)) return { text: NONE, sr: 'not available', estimated: false }
  const d = formatDuration(ms), s = spokenDuration(ms)
  if (basis === 'measured') return { text: d, sr: `${s}, ${MEASURED}`, estimated: false }
  if (basis === 'estimated') return { text: `est. ${d}`, sr: `${s}, estimated`, estimated: true }
  return { text: `partly est. ${d}`, sr: `${s}, ${MIXED}`, estimated: true }
}

/** The full basis sentence for one part of one figure. */
function basisLine(part, basis, speedBasis, samples) {
  const est = join(estimateTitle(part), speedNote(speedBasis, samples))
  if (basis === 'measured') return MEASURED
  if (basis === 'estimated') return est
  return `${MIXED}: some calls ${MEASURED}, the rest ${est}`
}

/** The header help text for the given parts (one control per table). */
export function helpText(parts) {
  const lines = (parts || []).map(p => `${PART_NAME[p] || p}: "est." means ${estimateTitle(p)}.`)
  return [
    ...lines,
    `The speed is the model's median measured output speed ("from N timed calls"), or, when none is measured yet, it ${DEFAULT_SPEED}.`,
    `"${MIXED}": some calls ${MEASURED}, the rest estimated. A value without "est." is ${MEASURED}.`,
    `${NONE}: not reported (an older core, or no basis for an estimate).`,
    ...((parts || []).includes('thinking') ? ['A model whose estimated calls have no thinking tokens shows "—", not 0.'] : []),
  ].join(' ')
}

/** The three parts of one call's output time. A call without `output_timing` (older core) is "—" throughout. */
export function callTiming(call) {
  const t = (call && call.output_timing) || {}
  return { thinking: timeCell(t.thinking_ms, t.basis), answer: timeCell(t.answer_ms, t.basis), toolRequest: timeCell(t.tool_request_ms, t.basis) }
}

/** Lines for the per-call calculation panel: each part with its full basis and this call's speed basis. */
export function timingDetail(call) {
  const t = call && call.output_timing
  if (!t) return [`output timing: ${NONE} (not reported by this core)`]
  const fields = [['thinking', t.thinking_ms], ['answer', t.answer_ms], ['toolRequest', t.tool_request_ms]]
  const lines = fields.filter(([, ms]) => known(ms, t.basis))
    .map(([p, ms]) => `${PART_NAME[p]} ${formatDuration(ms)}: ${basisLine(p, t.basis, t.speed_basis, t.speed_samples)}`)
  return lines.length ? lines : [`output timing: ${NONE} (no basis for an estimate)`]
}

/** The Thinking cell of a per-model row. */
export function modelThinking(m) {
  const r = m || {}
  return timeCell(r.thinking_ms_total, r.thinking_basis)
}

/** The unfiltered calls URL for a span. */
export const callsBase = spanId => `/api/llm-usage/calls?span_id=${encodeURIComponent(spanId)}`

/** Read a span's calls under a client selection (array); a 503 on the filtered read falls back to all clients. */
export function readCalls(fetcher, spanId, selected) {
  return readUsage(fetcher, callsBase(spanId), clientsParam(selected || []))
}

export const STALE = 'could not refresh; showing the last load'
const LOAD_FAILED = 'Could not load the calls for this run.'

/** Next {span, q, v, note, fellBack} state. The run and the selection are both part of the scope: rows of another
 *  scope are never kept. A failed filtered read shows no rows; a failed refresh of the same unfiltered scope keeps
 *  the rows with a visible stale note; a later success clears the note. */
export function callsState(prev, span, q, result) {
  const r = result || {}
  const same = !!prev && prev.span === span && prev.q === q
  if (r.ok) {
    const u = usageView({ clientsQ: q, ok: true, data: r.data, prev: same ? prev.v : null })
    return { span, q, v: u.data, note: r.fellBack ? FELL_BACK : '', fellBack: !!r.fellBack }
  }
  if (q) return { span, q, v: null, note: usageView({ clientsQ: q, ok: false, data: null, prev: null }).note, fellBack: false }
  if (same && prev.v != null) return { span, q, v: prev.v, note: STALE, fellBack: !!prev.fellBack }
  return { span, q, v: null, note: LOAD_FAILED, fellBack: false }
}

/** The scope line above the call list when a selection is carried in the URL; null for all clients. */
export function callsScope(selected) {
  const sel = Array.isArray(selected) ? selected : []
  if (!sel.length) return null
  return { title: clientTitle(sel, []), note: 'Filtered by client: this call list and its totals. Other figures on this page show all clients.' }
}

/** What the widget shows for the current run and selection: { rows, data, loaded, note, scope }. A state of another
 *  scope shows nothing. The scope line appears only when the shown data really is filtered (not after a fallback). */
export function callsView(st, span, q, selected) {
  const match = !!st && st.span === span && st.q === q
  const data = match ? st.v : null
  const fellBack = match && !!st.fellBack
  return {
    data,
    rows: data && Array.isArray(data.calls) ? data.calls : [],
    loaded: data != null,
    note: match ? st.note || '' : '',
    scope: fellBack ? null : callsScope(selected),
  }
}

/** Empty-state text: claims emptiness only after a clean successful read. */
export function callsEmptyText({ loaded, note, scope }) {
  if (!loaded || note) return 'No calls to show'
  return scope ? 'No LLM calls from the selected clients in this run' : 'No LLM calls recorded for this run'
}

/** The scope a call-list state belongs to: the run (span) and the selection. */
export const scopeKey = (span, q) => `${span == null ? '' : span}|${q || ''}`

/** The open per-call panel index; closed whenever the scope (run or selection) changes. */
export const nextOpen = (open, prevKey, key) => (prevKey === key ? open : null)
