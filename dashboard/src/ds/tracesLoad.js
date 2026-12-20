// Traces page loading rules (pure helpers; the page only wires them to fetch).
//  - a page of calls is the newest PAGE_CALLS rows; older ones come on demand with the X-Next-Before cursor
//  - a live tick re-reads the (cheap) span list; the calls and messages of the open span are read again only when that
//    span's own row changed, so a busy system no longer re-reads every call on every tick
export const PAGE_CALLS = 200
export const PAGE_MESSAGES = 100

/** What changes when a span gets new work: its call count, its end and its token totals. */
export function spanSignature(span) {
  if (!span) return ''
  return [span.call_count, span.end_time, span.total_input_tokens, span.total_output_tokens].map(v => (v == null ? '' : v)).join('|')
}

/** The paging headers of a /calls or /messages answer: { more, before } ('' when there is nothing older). */
export function pageInfo(headers) {
  const get = n => (headers && typeof headers.get === 'function' ? headers.get(n) : null)
  const more = get('X-Has-More') === '1'
  return { more, before: more ? (get('X-Next-Before') || '') : '' }
}

/** The newest page read again while older pages are on screen: keep the older rows (before the page's first row),
 *  take the fresh page for the rest. Returns the merged rows, oldest first. */
export function mergeNewest(current, fresh) {
  if (!Array.isArray(fresh) || fresh.length === 0) return Array.isArray(current) ? current.slice() : []
  const first = fresh[0].timestamp
  const older = (current || []).filter(c => c.timestamp < first)
  return older.concat(fresh)
}

/** An older page read: put it in front, dropping rows already on screen. */
export function prependOlder(current, older) {
  const have = new Set((current || []).map(c => c.packet_id))
  return (older || []).filter(c => !have.has(c.packet_id)).concat(current || [])
}

/** Whether a tick should read the open span's calls again: a different span, nothing read yet, or its row changed. */
export function shouldReloadCalls({ shownSpanId, shownSignature }, spanId, span) {
  if (!spanId) return false
  if (shownSpanId !== spanId) return true
  return spanSignature(span) !== shownSignature
}

/** The label of a span in the picker: its id, agent and number of calls (the list carries call_count). */
export function spanLabel(s) {
  const id = s.span_id || s.id
  const n = s.call_count != null ? s.call_count : s.total_calls
  return `${id}${s.agent_id ? ` — ${s.agent_id}` : ''}${n != null ? ` (${n} calls)` : ''}`
}

/** The row of a span in the list, by id. */
export function findSpan(spans, id) {
  return (spans || []).find(s => (s.span_id || s.id) === id)
}
