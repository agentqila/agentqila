// The run a span belongs to, as a chip (user request 2026-12-01: "a run id mentioned in the span"). Pure.
// The span carries `run_id` (string or null, as stored; never guessed). A null run reads "No run", never blank.
import { shortId } from './scopeSearch.js'

const RUN_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

/** {runId, text, title, muted}: `Run <first 8 chars>` with the full id as title; 'No run' (muted) without a valid run id. */
export function runChip(runId) {
  const id = typeof runId === 'string' && RUN_ID.test(runId) ? runId.toLowerCase() : ''
  if (!id) return { runId: '', text: 'No run', title: 'This span was not recorded in a run.', muted: true }
  return { runId: id, text: `Run ${shortId(id)}`, title: id, muted: false }
}

/** Whether a span row shows its run chip: always outside a run view (pageRun ''), else only when it differs from the page's run. */
export function showRowRun(spanRun, pageRun) {
  if (!pageRun) return true
  return String(spanRun || '').toLowerCase() !== String(pageRun).toLowerCase()
}
