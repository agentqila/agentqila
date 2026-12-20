// Run page Guard strip and latency block extras (wireframe Guard board). Pure.
import { runActivity } from './runDebug.js'

const isNum = (v) => typeof v === 'number' && Number.isFinite(v)

/** Held requests of this run family from the proxy's live paused list (run id or root session id in the family). */
export function heldForRun(paused, ids) {
  const set = ids instanceof Set ? ids : new Set(ids || [])
  return (Array.isArray(paused) ? paused : []).filter((h) => h && (set.has(h.run_id) || set.has(h.session))).length
}

/** "2 in debug" for the strip, '' when the live list cannot be read (debug off, not allowed). */
export function heldBadgeText(state, n) {
  return state === 'ok' ? `${n} in debug` : ''
}

/** Guard strip actions for the run's state: a Stop action on a finished run becomes a disabled 'Run ended' (a finished run
    has nothing left to stop); Resume is untouched. -> the same objects, plus {disabled, reason} on a changed one. */
export function stripActionsFor(actions, run, held = 0, now = Date.now()) {
  const finished = runActivity({ lastActivity: run && run.ended_at, held, now }).state === 'finished'
  return (Array.isArray(actions) ? actions : []).map((a) => (finished && a.stop
    ? { ...a, label: 'Run ended', disabled: true, reason: 'The run is finished: there is nothing left to stop' } : a))
}

/** Latency of the run's requests (ms, from /requests): count with a latency, P50, P95, max and the slowest request.
    This is the total time of a request (arrival at the proxy to the reply), so it holds provider time and AgentQila
    time together; the split is not served (capture item guard-run-latency-split). null when no request carries a latency. */
export function latencySummary(requests) {
  const rows = (Array.isArray(requests) ? requests : []).filter((r) => r && isNum(r.latency_ms))
  if (!rows.length) return null
  const v = rows.map((r) => r.latency_ms).sort((a, b) => a - b)
  const at = (p) => v[Math.min(v.length - 1, Math.max(0, Math.ceil(p * v.length) - 1))]
  const slow = rows.reduce((m, r) => (r.latency_ms > m.latency_ms ? r : m), rows[0])
  const bySource = rows.reduce((m, r) => { const k = r.latency_source || 'unknown'; m[k] = (m[k] || 0) + 1; return m }, {})
  return { n: v.length, p50: at(0.5), p95: at(0.95), max: v[v.length - 1], slowest: { requestId: slow.request_id || null, turn: slow.turn_seq ?? null, ms: slow.latency_ms }, bySource }
}
