// Run interventions (ops O5): URLs, honest words for verdicts and outcomes, the mark form check, refusal texts and the
// privilege rule. Pure. The actions a run offers come from GET /api/runs/{id}/controls (the Rust core decides).
import { minutesText } from './stuckAlerts.js'

const RUN_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const ok = (id) => typeof id === 'string' && RUN_ID.test(id)

export const controlsUrl = (id) => (ok(id) ? `/api/runs/${id.toLowerCase()}/controls` : '')
export const historyUrl = (id) => (ok(id) ? `/api/runs/${id.toLowerCase()}/interventions` : '')

const win = (s) => minutesText(typeof s === 'number' && s > 0 ? s : 600)

/** The verification verdict of one intervention. */
export function verdictText(v, windowS) {
  switch (v) {
    case 'progress_seen_after': return 'Progress seen after'
    case 'run_ended_after': return `Run ended within ${win(windowS)}`
    case 'no_progress_within_window': return `No progress within ${win(windowS)}`
    case 'pending': return `Watching (${win(windowS)} window)`
    default: return '—'
  }
}

const OUTCOMES = {
  sent: 'Delivered to the workspace channel',
  failed: 'Not delivered (the channel refused it)',
  timeout: 'Not delivered (no answer in time)',
  refused_by_outbound_policy: 'Not delivered (address not allowed)',
  sending: 'Not delivered (outcome not recorded)',
  recorded: 'Recorded',
}
export const outcomeText = (o) => OUTCOMES[o] || 'Recorded'

/** {reason?, days?}: what is wrong with a mark-as-expected form (empty when it may be sent). */
export function validateMark(reason, days) {
  const errs = {}
  const r = typeof reason === 'string' ? reason.trim() : ''
  if (!r) errs.reason = 'Say why this run is expected to be quiet.'
  else if (r.length > 200) errs.reason = 'At most 200 characters.'
  const d = Number(days)
  if (!Number.isInteger(d) || d < 1 || d > 30) errs.days = 'Between 1 and 30 days.'
  return errs
}

/** The mark form while typing: {valid, counter ('n/200'), message (the first problem, '' when valid)}. */
export function markFormState(reason, days) {
  const e = validateMark(reason, days)
  const n = typeof reason === 'string' ? reason.trim().length : 0
  return { valid: !e.reason && !e.days, counter: `${n}/200`, message: e.reason || e.days || '' }
}

export const RATE_TEXT = 'Rate limited: one notification per run every 10 min, and the workspace has an hourly cap shared with the stuck alerts.'
export const NEEDS_CONFIG = 'Needs the config privilege (admin role): this sends a message outside the system.'

/** What a refused or failed POST means, in words. */
export function postErrorText(status, body) {
  const b = body || {}
  if (status === 429) return RATE_TEXT
  if (status === 502) return `Not delivered: ${outcomeText(b.outcome).replace(/^Not delivered \((.*)\)$/, '$1')}. The attempt is recorded.`
  if (status === 403) return NEEDS_CONFIG
  if (status === 409 && b.error === 'duplicate') return 'This was already recorded a moment ago.'
  if (status === 409) return 'The run no longer offers this action (its state changed). Reload to see what it offers now.'
  if (status === 503 && b.error === 'audit_unavailable') return 'Not done: the audit log could not be written, so nothing was changed.'
  if (status === 400 && b.error) return `Not accepted: ${String(b.error).replace(/_/g, ' ')}.`
  return 'Not done: the dashboard could not record it.'
}

/** May this person use a control? The core's permission list when loaded; the role otherwise (config = admin). */
export function mayUse(control, role, permissions) {
  const need = (control && control.permission) || 'read'
  if (Array.isArray(permissions)) return permissions.includes(need)
  if (need === 'read') return true
  if (need === 'write') return role === 'admin' || role === 'operator'
  return role === 'admin'
}
