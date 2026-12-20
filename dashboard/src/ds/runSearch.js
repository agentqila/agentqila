/* Run search for the Topology page: what a person remembers (id prefix or full id, title, agent/client, model, status)
   -> the API request and the rows to show. Pure functions, no React. A figure the backend did not record is null here,
   and the view shows it as "No data available". */
import { rangeHours, DEFAULT_RANGE } from './scope.js'

export const SEARCH_LIMIT = 50          // rows shown for a text search (the server matches before it limits)
export const STATUS_SCAN_LIMIT = 200    // a status word is matched here, over the newest runs of the range
export const STATUS_WORDS = ['active', 'ended', 'errors']
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const num = v => (Number.isFinite(Number(v)) ? Number(v) : 0)

export const shortId = id => String(id || '').slice(0, 8)
export const isFullId = text => UUID.test(String(text || '').trim())

/** Status from recorded fields only: warm in the proxy (active), else ended; errors is recorded separately. */
export function runStatus(r) {
  if (r && r.active) return 'active'
  return r && (r.ended_at || r.family_ended_at) ? 'ended' : null
}
export const hasErrors = r => num(r && r.errors) > 0

/** The status a text stands for, or '' when the text is a normal search. */
export const statusWord = text => { const t = String(text || '').trim().toLowerCase(); return STATUS_WORDS.includes(t) ? t : '' }

/** -> {params, mode, limit, text, status}. mode 'server' = the text goes to GET /api/runs as q; 'status' = the newest
    STATUS_SCAN_LIMIT runs are read and filtered here (the API has no status filter); 'recent' = no text. */
export function searchRequest(text, range = DEFAULT_RANGE, now = Date.now()) {
  const t = String(text || '').trim().slice(0, 64)
  const sw = statusWord(t)
  const limit = sw ? STATUS_SCAN_LIMIT : SEARCH_LIMIT
  const params = new URLSearchParams({ since: new Date(now - rangeHours(range) * 3600e3).toISOString(), limit: String(limit), sort: 'recent' })
  if (t && !sw) params.set('q', t)
  return { params, mode: sw ? 'status' : t ? 'server' : 'recent', limit, text: t, status: sw }
}

/** Client side filter for what the API cannot match (status words); text searches are already filtered by the server. */
export function applyStatus(runs, status) {
  const l = Array.isArray(runs) ? runs : []
  if (!status) return l
  return l.filter(r => (status === 'errors' ? hasErrors(r) : runStatus(r) === status))
}

/** One result row: only recorded values, null for the rest. */
export function resultRow(r) {
  return {
    id: r.run_id, short: shortId(r.run_id), title: r.title || r.agent_name || '', client: r.client || '', agent: r.agent_name || '',
    model: r.model || '', started: r.started_at || null, status: runStatus(r), errors: num(r.errors),
    cost: r.total_cost_usd == null ? null : num(r.total_cost_usd), costApprox: !!r.total_cost_approximate,
    subagents: r.subagents == null ? null : num(r.subagents),
  }
}

/** The sentence stating how much was searched, so a cut list is never silent. */
export function searchNote(req, got, rangeLabel) {
  if (req.mode === 'status') return `Searching the newest ${req.limit} runs of the last ${rangeLabel} for status "${req.status}"${got >= req.limit ? ' (more runs exist in range than were searched)' : ''}.`
  if (got >= req.limit) return `Showing the newest ${req.limit} ${req.mode === 'server' ? 'matches' : 'runs'} of the last ${rangeLabel}: more exist, type more of the id, title, agent or model to narrow it.`
  return `${got} ${req.mode === 'server' ? 'matching ' : ''}run${got === 1 ? '' : 's'} in the last ${rangeLabel}.`
}
