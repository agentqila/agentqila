/* Span focus of the run Timeline tab (pure): `?span=<id>` (a stuck tool call's link) names one event; find its turn so the
   tab opens it, scrolls to it and marks the row (aria-current). An id not in the loaded window is said, not ignored. */

const UUID = /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/

/** A usable span id from the query value (lower case), else ''. */
export const cleanSpan = (v) => (typeof v === 'string' && UUID.test(v) ? v.toLowerCase() : '')

/** The DOM id of an event row's span. */
export const spanRowId = (span) => `tl-span-${span}`

/** { span, turnSeq, found }: the turn (turn_seq) holding the span among `turns` ([{turn_seq, events}]). */
export function spanFocus(turns, span) {
  const s = cleanSpan(span)
  if (!s) return { span: '', turnSeq: null, found: false }
  for (const t of Array.isArray(turns) ? turns : []) {
    if ((Array.isArray(t.events) ? t.events : []).some((e) => String(e.span_id || '').toLowerCase() === s)) {
      return { span: s, turnSeq: t.turn_seq, found: true }
    }
  }
  return { span: s, turnSeq: null, found: false }
}

export const SPAN_MISSING = 'span not in this view: the tool call is not among the events loaded for this run'
