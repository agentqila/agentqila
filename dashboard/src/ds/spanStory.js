// The span page and the Connect / Debug tabs (plan 2026-11-08-every-page-tells-a-story, slice S8). Pure.
// The span read (GET /api/spans) carries no run id, so the run comes from the link that opened the page (?run=, added by
// ds/entityLinks for span / tool-call links from a run); without it the page says the run is not known here.
import { ancestryHops } from './runPath.js'
import { shortId } from './scopeSearch.js'

const RUN_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const get = (p, k) => (p && typeof p.get === 'function' ? p : new URLSearchParams(String(p || '').replace(/^\?/, ''))).get(k) || ''
export const paramRun = (p) => { const v = get(p, 'run'); return RUN_ID.test(v) ? v.toLowerCase() : '' }

/** The run of ?run= only once GET /api/runs/{id} answered for that very run ('' while unread, on a failure, a 404 or an
    answer for another run): an unverified id never names the span's run, draws a hop or links a root. */
export function verifiedRun(runId, detail) {
  const r = detail && detail.run
  return runId && r && String(r.run_id || r.id || '').toLowerCase() === String(runId).toLowerCase() ? runId : ''
}

/** {text, tone, basis} for a span page; null before the span is read. */
export function spanStory(span, runId) {
  if (!span) return null
  const name = span.name || span.agent_id || 'This span'
  if (!runId) return { text: `${name}: its run is not known on this page (open it from a run to see where it came from).`, tone: 'plain', basis: '' }
  const ms = typeof span.duration_ms === 'number' && Number.isFinite(span.duration_ms) ? span.duration_ms : null
  return { text: `${name}${ms != null ? ` took ${(ms / 1000).toFixed(1)}s` : ''} in run ${shortId(runId)}.`, tone: 'plain', basis: ms != null ? 'measured' : '' }
}

/** Root-first hops from the span's run to the span ([] without a run). */
export const spanHops = (spanId, runId, name, runs) => (runId ? ancestryHops({ kind: 'span', id: spanId, run_id: runId, tool: name || '' }, { [runId]: { id: runId }, ...runs }) : [])

const open = (label, to) => ({ action: { label, to }, allowed: true, perm: '' })
/** The next step after each Connect tab (its own controls, copy / check / run, are on the tab itself). */
export function connectTabAction(tab) {
  if (tab === 'connect') return open('Check that the sources report', '/connect/sources')
  if (tab === 'sources') return open('Open the runs that arrived', '/runs')
  if (tab === 'routing') return open('Check that the agents report', '/connect/sources')
  if (tab === 'playground') return open('Compare setups with evidence', '/offline-eval/setups')
  return null
}
/** The next step after each Debug tab; stepping needs write. */
export function debugTabAction(tab, { role } = {}) {
  if (tab === 'held') return open('See who may use debug mode', '/debug/setup')
  // the server needs write for POST /v1/debug/paused/... and /v1/debug/breakpoints
  if (tab === 'setup') return { action: { label: 'Step through a held request', to: '/debug/step' }, allowed: role !== 'viewer', perm: 'write' }
  if (tab === 'step') return open('Back to the held requests', '/debug')
  return null
}
