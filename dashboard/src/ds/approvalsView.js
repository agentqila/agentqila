// The Approvals page (registry approval queue), from GET /api/approvals and GET /api/approvals/{id}. Formatting and
// wording only: who may act is decided by the server (Rust decide, `can` in the answer); this file never decides.

import { pendingApprovals } from './overviewAttention.js'

/** Status chip words and tones. */
export const STATUS = {
  pending_review: { label: 'Waiting for review', tone: 'warn', help: 'No approver has acted yet.' },
  in_workflow: { label: 'In approval', tone: 'warn', help: 'A workflow stage is open: more approvals are needed.' },
  changes_requested: { label: 'Changes requested', tone: 'info', help: 'A reviewer asked the submitter for changes. The history keeps the comment.' },
  approved: { label: 'Approved', tone: 'ok', help: 'All required approvals are recorded. The item can resolve.' },
  rejected: { label: 'Rejected', tone: 'bad', help: 'A reviewer rejected it. This is final.' },
  withdrawn: { label: 'Withdrawn', tone: 'plain', help: 'The submitter took it back.' },
  revoked: { label: 'Revoked', tone: 'bad', help: 'It was approved, then revoked. It no longer resolves.' },
}
export const statusInfo = s => STATUS[s] || { label: String(s || 'Unknown'), tone: 'plain', help: '' }
export const OPEN = ['pending_review', 'in_workflow', 'changes_requested']
const CLOSED = ['rejected', 'withdrawn', 'revoked']

export const VIEWS = [
  { id: 'pending', label: 'Pending for me', help: 'Open requests you may approve at their scope.' },
  { id: 'mine', label: 'Mine', help: 'Requests you submitted.' },
  { id: 'all', label: 'All', help: 'Every request of your organization that you may see.' },
]

/** The words the page explains in place (each has an (i) on the page). */
export const DEFINITIONS = {
  approval: { term: 'Approval', plain: 'A named person agreeing that an asset (an agent, tool or server) may be registered and found by others. Nothing resolves until it is approved.', example: 'A catalog admin approves a new weather tool for the staging namespace.' },
  two_person: { term: 'Two-person rule', plain: 'Some requests, such as public or production ones, need two different approvers before they count.', example: 'Two approvers from the platform group sign off a production agent.' },
  separation: { term: 'Separation of duties', plain: 'The person who submitted a request, or who owns the asset, cannot approve it. The approvals engine enforces this; this page only shows it.', example: 'You submitted the tool, so someone else must approve it.' },
  two_key: { term: 'Two-key', plain: 'A request that crosses organizations needs one approver from each organization, and they must be two different people. Neither organization can approve alone.', example: 'Acme and a partner each approve sharing one tool; the request stays open until both keys are present.' },
}

/** The actions in display order: URL id, label and what the dialog says. Every action needs a reason. */
export const ACTIONS = [
  { id: 'approve', label: 'Approve', tone: 'ok', confirm: 'Approve', body: 'Record your approval. It is written to the audit log with your name and your reason.' },
  { id: 'reject', label: 'Reject', tone: 'bad', danger: true, confirm: 'Reject', body: 'Reject this request. This is final. The submitter sees your reason.' },
  { id: 'request-changes', label: 'Request changes', tone: 'info', confirm: 'Request changes', body: 'Send the request back to the submitter with your reason. Nothing is lost from its history.' },
  { id: 'comment', label: 'Comment', tone: 'plain', confirm: 'Add comment', body: 'Add a note to the request history. It does not approve or reject.' },
  { id: 'delegate', label: 'Delegate', tone: 'plain', confirm: 'Delegate', body: 'Hand your review to another named person who is not the submitter or the owner.', needsTo: true },
  { id: 'withdraw', label: 'Withdraw', tone: 'plain', danger: true, confirm: 'Withdraw', body: 'Take your request back. You can submit again later.' },
  { id: 'revoke', label: 'Revoke', tone: 'bad', danger: true, confirm: 'Revoke', body: 'Revoke an approved registration. It stops resolving at once. This is recorded in the audit log.' },
]
export const actionInfo = id => ACTIONS.find(a => a.id === id) || null

/** The buttons of one request: each with whether it is allowed and, when not, why (the server's words). Actions that
 *  do not apply to the request's state (`not_open`) are left out; an action the server did not answer for is left out. */
export function buttonsFor(can) {
  const c = can && typeof can === 'object' ? can : {}
  return ACTIONS.filter(a => c[a.id] && c[a.id].reason !== 'not_open').map(a => ({
    ...a, allowed: c[a.id].allowed === true, reason: c[a.id].reason || '', text: c[a.id].text || '',
  }))
}

/** Counts per chip over the rows loaded: all, open, approved, closed. */
export function chipCounts(rows) {
  const r = Array.isArray(rows) ? rows : []
  return [
    { id: 'all', label: 'All', count: r.length },
    { id: 'open', label: 'Open', count: r.filter(x => OPEN.includes(x.status)).length },
    { id: 'approved', label: 'Approved', count: r.filter(x => x.status === 'approved').length },
    { id: 'closed', label: 'Closed', count: r.filter(x => CLOSED.includes(x.status)).length },
  ]
}
export function byChip(rows, chip) {
  const r = Array.isArray(rows) ? rows : []
  if (chip === 'open') return r.filter(x => OPEN.includes(x.status))
  if (chip === 'approved') return r.filter(x => x.status === 'approved')
  if (chip === 'closed') return r.filter(x => CLOSED.includes(x.status))
  return r
}

export const listUrl = view => `/api/approvals?view=${VIEWS.some(v => v.id === view) ? view : 'all'}`

/** The empty-state wording: honest about a missing backend, else about the view. */
export function emptyState(backend, view, hadRows) {
  if (backend && backend.connected === false) {
    return { kind: 'no-backend', title: 'No approvals backend connected', body: 'Requests to register an asset appear here once an approvals engine is connected. Until then there is nothing to approve, and an empty list does not mean nothing was submitted.' }
  }
  if (hadRows) return { kind: 'filtered', title: 'No requests match', body: 'Change the status chip or the filter to see the others.' }
  if (view === 'pending') return { kind: 'none', title: 'Nothing is waiting for you', body: 'No open request is at a scope where you may approve.' }
  if (view === 'mine') return { kind: 'none', title: 'You have submitted no requests', body: 'A request appears here when you submit an asset for registration.' }
  return { kind: 'none', title: 'No requests', body: 'Nothing has been submitted for approval in your organization.' }
}

export function fmtTime(t) {
  const n = Number(t)
  if (!Number.isFinite(n) || n <= 0) return ''
  return new Date(n * 1000).toISOString().replace('T', ' ').slice(0, 16) + ' UTC'
}

/** One audit-trail line. */
export function eventLine(e) {
  const x = e || {}
  return { when: fmtTime(x.at), actor: String(x.actor || 'unknown'), action: String(x.action || ''), reason: String(x.reason || '') }
}

/** The two-key panel: which organization holds its key, which is missing. null when the request is not cross-org. */
export function twoKeyModel(tk) {
  if (!tk || !Array.isArray(tk.orgs)) return null
  const held = new Map((tk.held || []).map(h => [h.org, h.sub]))
  return { rows: tk.orgs.map(o => ({ org: o, held: held.has(o), by: held.get(o) || '' })), missing: Array.isArray(tk.missing) ? tk.missing : [] }
}

/** The message for a failed change, in words a person can act on. */
export function changeError(status, body) {
  const b = body && typeof body === 'object' ? body : {}
  if (status === 403) return b.message || 'You may not do this at this scope.'
  if (status === 409) {
    if (b.error === 'stale_request') return 'Someone changed this request just now. Close this, reload it and try again.'
    if (b.error === 'separation_of_duties') return b.message || 'The approvals engine refused: the submitter and the owner cannot act on their own request.'
    if (b.error === 'already_acted') return b.message || 'This organization already holds its key.'
    return b.message || 'This step is not possible in the current state of the request.'
  }
  if (status === 404) return 'This request is not available to you.'
  if (status === 422) return b.message || 'Check the reason and try again.'
  if (status === 503) return b.error === 'audit_unavailable' ? 'The audit log could not be written, so nothing was changed.' : (b.message || 'The approvals backend is not available, so nothing was changed.')
  return String(b.message || b.error || `The change was not saved (HTTP ${status}).`)
}

/** Validate the dialog before it is sent. Returns an error string or ''. */
export function checkDialog(action, reason, to) {
  if (!String(reason || '').trim()) return 'A reason is required.'
  if (String(reason).length > 1000) return 'The reason is too long (1000 characters at most).'
  const a = actionInfo(action)
  if (a && a.needsTo && !String(to || '').trim()) return 'Name the person to delegate to.'
  return ''
}

/** The Compliance 'Approvals pending' panel, from GET /api/approvals?view=pending ({ data, loading, error, denied }).
    The decision UI stays on the Approvals page; this only counts and links. */
export function approvalsPanelModel(load, now = Date.now()) {
  const l = load || {}
  const link = { label: 'Open Approvals', to: '/guard/approvals' }
  if ((l.data && l.data.denied) || l.denied) return { state: 'denied', link, text: 'You may not read the approval queue at this scope.' }
  if (l.error && !l.data) return { state: 'error', link, text: `The approval queue could not be read: ${l.error}` }
  if (!l.data) return { state: 'loading', link, text: 'Loading the approval queue…' }
  if (l.data.backend && l.data.backend.connected === false) return { state: 'no-backend', link, text: 'No approvals backend is connected, so nothing can be listed or decided.' }
  const p = pendingApprovals(l.data, now)
  return { state: 'ok', link, count: p.count, oldest: p.oldestDays == null ? null : `${Math.floor(p.oldestDays)} d`, stale: p.oldestDays != null && p.oldestDays > 3,
    text: p.count ? `${p.count} pending for you` : 'Nothing is waiting for your decision.' }
}

/** GET /api/approvals?view=pending through `fetcher` (apiFetch on the page). A 403 is an answer, not a failure: { denied: true }.
    Any other non-2xx, an error body or a network failure throws. */
export async function readPendingApprovals(fetcher) {
  const r = await fetcher(listUrl('pending'))
  if (r.status === 403) return { denied: true }
  let body = null
  try { body = await r.json() } catch { body = null }
  if (!r.ok || !body || typeof body !== 'object' || body.error) throw new Error(String((body && body.error) || `request failed (HTTP ${r.status})`))
  return body
}

/** The ?id= value of /approvals, accepted only as a plain request id; anything else is ignored (null). */
export function approvalIdParam(v) {
  const s = typeof v === 'string' ? v : ''
  return /^[A-Za-z0-9_.-]{1,128}$/.test(s) && !/^\.+$/.test(s) ? s : null
}
