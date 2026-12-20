// The findings strip over the server workflow state of findings (findings-state: GET /api/findings/state,
// POST /api/findings/{key}/action; docs/findings-state.md). Pure. Plan 2026-11-08 slice S3 (dashboard side).
import { validKey, hidden, rowAnnotation } from './findingState.js'

export const UNAVAILABLE_NOTE = 'Workflow state unavailable here: every finding shows as open.'
const DAY = 24 * 3600e3

/** [{id, evidence}] for useFindingState: valid keys only; evidence = the occurrence stamp, so new occurrences reopen. */
export function stateItems(findings) {
  return (Array.isArray(findings) ? findings : [])
    .filter((f) => f && validKey(f.key))
    .map((f) => ({ id: f.key, evidence: String(f.occurrences ?? f.evidence_total ?? '') }))
}

/** {findings (with annotation, stateful), handled (hidden by their state), note, actions (may the strip act)}. view =
    the useFindingState result ({source: server|local|loading, states}); pending = the keys with a request in flight. */
export function withState(findings, view, now = Date.now(), pending = null) {
  const src = (view && view.source) || 'loading'
  const states = (view && view.states) || {}
  const out = []
  let handled = 0
  for (const f of Array.isArray(findings) ? findings : []) {
    if (!f) continue
    const stateful = validKey(f.key)
    const st = src === 'server' && stateful ? states[f.key] : null
    if (st && hidden(st, now)) { handled++; continue }
    out.push({ ...f, stateful, annotation: st ? rowAnnotation(st) : '', version: st ? st.version : undefined, pending: !!(pending && pending.has(f.key)) })
  }
  return { findings: out, handled, note: src === 'local' ? UNAVAILABLE_NOTE : '', actions: src === 'server' }
}

/** The actions the strip itself offers (fix, dismiss and assign need a reason or a person: they stay on the full list). */
export const STRIP_ACTIONS = [
  { action: 'ack', label: 'Acknowledge', opts: () => ({}) },
  { action: 'snooze', label: 'Snooze 1 day', opts: (now = Date.now()) => ({ until: now + DAY }) },
]
