// View helpers of the Anomalies and flagged-agent pages. The detector (a per-agent baseline) does not exist yet, so
// nothing here produces an anomaly: it only holds the wireframe's fixed vocabulary (levels, statuses, ladder steps)
// and a clearly labelled "candidate signals" list taken from existing run facts.
const num = (x) => (typeof x === 'number' && Number.isFinite(x) ? x : 0)
const arr = (x) => (Array.isArray(x) ? x : [])

/** Criticality levels of an agent and what each level means (descriptions from the wireframe, not data). */
export const CRITICALITY = [
  { level: 'Low', who: 'sandbox, read-only' },
  { level: 'Medium', who: 'edits code or data' },
  { level: 'High', who: 'writes to shared systems' },
  { level: 'Critical', who: 'money, card or secret data' },
]

export const LADDER_STEPS = [
  { n: 1, name: 'Warn', text: 'The owner is told.' },
  { n: 2, name: 'Pause (debug hold)', text: 'The next request waits in debug mode; nothing is lost.' },
  { n: 3, name: 'Stop with checkpoint', text: 'A checkpoint is saved first, then every further request is refused, so the run can be resumed.' },
]

export const STATUS_FILTERS = [
  { id: 'all', label: 'All' }, { id: 'watching', label: 'Watching' }, { id: 'paused', label: 'Paused' },
  { id: 'stopped', label: 'Stopped' }, { id: 'expected', label: 'Expected' },
]

/** The state words of a flagged agent (never colour alone). */
export const AGENT_STATES = [
  { id: 'watching', label: 'Watching', note: 'No action is forced yet; the owner is warned.' },
  { id: 'suspected', label: 'Suspected', note: 'A pause is recommended while the owner checks.' },
  { id: 'confirmed', label: 'Confirmed', note: 'Confirmed outside its grants: stopping with a checkpoint is recommended.' },
]

/** Filter pills with counts. `items` is the (today always empty) anomaly list: [{status}]. */
export function filterCounts(items) {
  const list = arr(items)
  return STATUS_FILTERS.map(f => ({ ...f, count: f.id === 'all' ? list.length : list.filter(a => a.status === f.id).length }))
}

/** One sentence about the list; says plainly when detection is off. */
export function headline(items, detectorOn) {
  if (!detectorOn) return 'Anomaly detection is not enabled, so nothing is listed.'
  const c = filterCounts(items)
  const n = (id) => c.find(x => x.id === id).count
  return `${n('all')} anomalies: ${n('paused')} paused, ${n('stopped')} stopped with checkpoint, ${n('watching')} being watched, ${n('expected')} marked expected.`
}

/** Candidate signals from existing run facts: the runs with the most turns and the highest cost. They are NOT anomalies
 * (no per-agent baseline exists); they only say where to look first. Returns {byTurns, byCost}, each at most `n` rows
 * and only rows with a positive value. */
export function candidateRuns(runs, n = 5) {
  const list = arr(runs).filter(r => r && r.run_id)
  const top = (key) => list.filter(r => num(r[key]) > 0).sort((a, b) => num(b[key]) - num(a[key])).slice(0, n)
    .map(r => ({ run_id: r.run_id, title: r.title || r.first_prompt || r.run_id, value: num(r[key]) }))
  return { byTurns: top('turns'), byCost: top('total_cost_usd'), total: list.length }
}

/** Where detection and the review workflow live. This page has no detector and no response endpoint, so it links there
    instead of showing actions that can never be used. */
export const RESPONSE_HOME = { to: '/incidents', label: 'Open Incidents', text: 'Detection and response live on the Incidents page: it finds measures far from their own history, groups them into incidents and records the review.' }
