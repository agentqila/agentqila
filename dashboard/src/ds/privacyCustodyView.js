// View model of the re-identification custody page (GET/POST /api/privacy/reident, privacy_custody.py). Pure: no React, no fetch.
// The server decides every step again (custodian role, not the requester, not an earlier approver, not expired); this file only
// decides what to SHOW. Rules: a raw identifier is never rendered (the list holds pseudonyms and account names only: the
// requester and approvers are shown as "you" / "another account", never by name), and the approve button appears only for a
// custodian who is not the requester (and has not approved already). The release step returns sealed copies, so this page does
// not offer it: releasing is a separate, deliberate act of a custodian, outside the page.
export const APPROVE_ACTION = 'privacy_reident_approve'
export const REQUEST_ACTION = 'privacy_reident_request'
export const MIN_REASON = 10
export const MAX_REASON = 500
export const NEEDED_APPROVALS = 2
export const CUSTODY_NOTE = 'A pseudonym can be linked back to a person only by a custodian, after two custodians other than the requester approve. Every step is recorded. A request expires on its own.'
export const REASON_NOTE = 'The reason is stored as typed and shown to the custodians. Do not put a name in it.'

const STATUS = { requested: 'Waiting for approval', approved: 'Approved', released: 'Released', expired: 'Expired' }
const ERROR_TEXT = {
  reason: `The reason must be ${MIN_REASON} to ${MAX_REASON} characters.`,
  unknown_pseudonym: 'This pseudonym is not stored for this workspace.',
  actor: 'Sign in again.',
  not_found: 'This request does not exist, or you cannot see it.',
  self_approval: 'You made this request, so you cannot approve it.',
  already_approved: 'You already approved this request.',
  not_pending: 'This request is no longer waiting for approval.',
  not_approved: 'This request is not approved yet.',
  already_released: 'This request was already released.',
  expired: 'This request expired.',
}
export const errorText = (code) => ERROR_TEXT[code] || `Refused by the server (${code || 'unknown'}).`

/** The comparable form the server stores for an account (NFC, casefolded, stripped, at most 255 characters). */
export const canon = (s) => String(s ?? '').normalize('NFC').toLowerCase().normalize('NFC').trim().slice(0, 255)

/** Whether the signed-in role may approve: the registered action ids the Rust core grants it (GET /api/auth/permissions). */
export const isCustodian = (permissions) => Array.isArray(permissions) && permissions.includes(APPROVE_ACTION)
export const mayRequest = (permissions) => Array.isArray(permissions) && permissions.includes(REQUEST_ACTION)

const asTime = (t) => { const d = new Date(t); return Number.isNaN(d.getTime()) ? null : d }

/** Rows for the list. `me` is the signed-in account name, `permissions` the registered action ids. */
export function requestRows(list, { me, permissions, now = Date.now() } = {}) {
  const custodian = isCustodian(permissions)
  const mine = canon(me)
  return (Array.isArray(list) ? list : []).map((r) => {
    const exp = asTime(r.expires_at)
    const expired = r.expired === true || r.status === 'expired' || (exp != null && r.expired == null && exp.getTime() <= now)
    const approvers = Array.isArray(r.approvers) ? r.approvers.map(canon) : []
    const requester = !!mine && canon(r.requested_by) === mine
    const approvedByMe = !!mine && approvers.includes(mine)
    const state = expired && r.status !== 'released' ? 'expired' : (r.status || 'requested')
    const canApprove = custodian && !!mine && !requester && !approvedByMe && state === 'requested'
    return {
      id: String(r.id), pseudonym: String(r.subject_pseudonym || ''), reason: String(r.reason || ''),
      state, statusLabel: STATUS[state] || state, expired: state === 'expired',
      approvals: approvers.length, needed: NEEDED_APPROVALS,
      progress: state === 'requested' ? `${approvers.length} of ${NEEDED_APPROVALS} approvals` : '',
      requestedBy: requester ? 'you' : 'another account',
      expiresAt: r.expires_at || '', expiryText: state === 'expired' ? `Expired ${r.expires_at || ''}`.trim() : r.expires_at ? `Expires ${r.expires_at}` : '',
      canApprove,
      whyNot: canApprove || state !== 'requested' ? '' : requester ? 'You made this request.' : approvedByMe ? 'You already approved it.' : !custodian ? 'Only a custodian can approve.' : '',
    }
  })
}

/** Pre-check of the request form; the server decides. Returns the problem text or null. */
export function requestProblem(pseudonym, reason) {
  if (!/^[0-9a-f]{16}$/.test(String(pseudonym || '').trim())) return 'A pseudonym is 16 lowercase hexadecimal characters.'
  const n = String(reason || '').trim().length
  if (n < MIN_REASON || n > MAX_REASON) return ERROR_TEXT.reason
  return null
}
export const requestBody = (pseudonym, reason) => ({ pseudonym: String(pseudonym).trim(), reason: String(reason).trim() })
