// View model of the shared scope search (components/ds/ScopeSearch.jsx): the session list of GET /api/scope/sessions and
// a search over a list of runs. Pure; nothing is guessed: a run with no recorded session is counted, never placed.
const arr = (x) => (Array.isArray(x) ? x : [])
const num = (x) => (typeof x === 'number' && Number.isFinite(x) ? x : 0)

export const SESSION_LIMIT = 50
export const RUN_SEARCH_LIMIT = 20
export const shortId = (id) => String(id || '').slice(0, 8)

/** The name a person recognises a session by: its first conversation's title, else the short id. */
export const sessionLabel = (s) => (s && typeof s.title === 'string' && s.title.trim()) || shortId(s && s.session_id)

/** Rows of the session picker, in the order the server sent (newest activity first). */
export function sessionRows(data) {
  return arr(data && data.sessions).filter((s) => s && s.session_id).map((s) => ({
    id: s.session_id, short: shortId(s.session_id), label: sessionLabel(s), client: s.client || '', runs: num(s.runs), family: num(s.run_family),
    subagents: Math.max(num(s.run_family) - num(s.runs), 0), started: s.started_at || '', last: s.last_active || '', tokens: num(s.tokens_saved),
  }))
}

/** The honest note on runs a session cannot contain, or '' when every run has one. */
export function unrecordedNote(data) {
  const n = num(data && data.runs_without_session); const t = num(data && data.runs_total)
  if (!n) return ''
  return `${n} of ${t} runs have no Session ID recorded (the agent did not send one), so no Session ID lists them.`
}

/** Runs matching a query on id, title or client (case-insensitive), at most `limit`; an empty query keeps the list. */
export function runMatches(runs, q, limit = RUN_SEARCH_LIMIT) {
  const needle = String(q || '').trim().toLowerCase()
  const rows = arr(runs).filter((r) => r && r.run_id)
  const hit = needle ? rows.filter((r) => [r.run_id, r.title, r.client].some((v) => String(v || '').toLowerCase().includes(needle))) : rows
  return hit.slice(0, limit)
}
