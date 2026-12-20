// Run states from GET /api/runs/ops (cc-runstate): the words, tone and evidence line of one state chip.
// Pure: the state, basis, threshold and time come from the core; this only says them.
import { minutesText } from './stuckAlerts.js'

/** The queue views, in the route's order. */
export const OPS_VIEWS = [
  { id: 'needs-me', label: 'Needs me' },
  { id: 'waiting', label: 'Waiting' },
  { id: 'stalled', label: 'Possibly stalled' },
  { id: 'all', label: 'All' },
]

const STATES = {
  generating: ['Generating', 'ok'],
  tool_running: ['Tool running', 'ok'],
  running: ['Running', 'ok'],
  waiting_approval: ['Waiting for approval', 'warn'],
  waiting_user: ['Waiting for user', 'warn'],
  waiting_child: ['Waiting for child agent', 'muted'],
  waiting_capacity: ['Waiting for capacity', 'muted'],
  possibly_stalled: ['Possibly stalled', 'bad'],
  disconnected: ['Disconnected?', 'bad'],
  completed: ['Completed', 'muted'],
  failed: ['Failed', 'bad'],
  cancelled: ['Cancelled', 'muted'],
  ended_unknown: ['Ended (no terminal event)', 'muted'],
  unknown: ['Unknown', 'muted'],
}

const CAUSES = {
  tool_over_limit: 'tool call over its limit',
  no_model_reply: 'no model reply recorded',
  agent_quiet: 'no activity after the last model reply',
}

const isNum = v => typeof v === 'number' && Number.isFinite(v)

/** {label, tone, basis, detail} of one /api/runs/ops row, or null for no row. */
export function runStateModel(row) {
  if (!row || typeof row !== 'object') return null
  const [label, tone] = STATES[row.state] || STATES.unknown
  const basis = row.basis === 'observed' ? 'observed' : 'inferred'
  const parts = []
  if (row.state === 'unknown' || !STATES[row.state]) {
    parts.push('no state evidence: this integration sends no activity, wait or heartbeat events')
  } else {
    parts.push(`${label} for ${isNum(row.age_s) ? minutesText(row.age_s) : '—'} (${basis})`)
  }
  if (row.cause && CAUSES[row.cause]) parts.push(CAUSES[row.cause])
  const t = row.threshold
  if (t && isNum(t.value_s) && t.rule) parts.push(`expected <= ${minutesText(t.value_s)} (rule: ${t.rule})`)
  const missing = Array.isArray(row.missing) ? row.missing : []
  if (row.state === 'possibly_stalled' && missing.includes('heartbeat')) parts.push('host heartbeat is unavailable')
  return { label, tone, basis, detail: parts.join('; ') }
}

const VIEW_IDS = OPS_VIEWS.map((v) => v.id)

/** A view the route accepts, else the default (`needs-me`). */
export function cleanView(v) {
  return VIEW_IDS.includes(v) ? v : 'needs-me'
}

/** GET /api/runs/ops for one view (an unknown view asks for `all`, as the route would answer). */
export function opsUrl(view, client = '') {
  const v = VIEW_IDS.includes(view) ? view : 'all'
  return `/api/runs/ops?view=${v}` + (client ? `&clients=${encodeURIComponent(client)}` : '')
}

/** The view tabs with the route's counts (null until an answer: never a stand-in number). */
export function viewTabs(d, current) {
  const counts = d && d.counts && typeof d.counts === 'object' ? d.counts : null
  return OPS_VIEWS.map((v) => ({ ...v, count: counts && isNum(counts[v.id]) ? counts[v.id] : null, current: v.id === current }))
}

/** Rows of an answer: {runId, client, model, row}. */
export function opsRows(d) {
  const rows = d && Array.isArray(d.rows) ? d.rows : []
  return rows.filter((r) => r && typeof r.run_id === 'string')
    .map((r) => ({ runId: r.run_id, client: r.client_label || r.client || '', model: runStateModel(r), row: r }))
}

/** The empty line of a view. */
export const EMPTY_TEXT = {
  'needs-me': 'No run needs you: nothing is waiting for an approval or a person.',
  waiting: 'No run is waiting for a child agent or provider capacity.',
  stalled: 'No run looks stalled.',
  all: 'No run has open activity in the last 24 h.',
}
