import { SNOOZE_MS, capEvidence } from './attention.js'
import { validKey } from './findingState.js'
// Client attention statuses <-> the server findings-state vocabulary (branch findings-state). Pure.
//   client   done      -> server fixed        (reason 'marked done in the UI')
//   client   snoozed   -> server snoozed      (until = at + 7 days)
//   client   dismissed -> server dismissed
//   client   open/reopen -> server open
//   server   acknowledged has no client button: a client reads it as open (it is still to be dealt with)
export const SERVER_STATUS = ['open', 'fixed', 'snoozed', 'dismissed', 'acknowledged']
export const DONE_REASON = 'marked done in the UI'

/** {status, reason?} the server would store for a client action; null for an unknown one. */
export function toServerAction(status) {
  if (status === 'done') return { status: 'fixed', reason: DONE_REASON }
  if (status === 'snoozed') return { status: 'snoozed' }
  if (status === 'dismissed') return { status: 'dismissed' }
  if (status === 'open' || status === 'reopen') return { status: 'open' }
  return null
}

/** The client status for a server one: fixed -> done; acknowledged and unknown -> open. */
export function fromServerStatus(status) {
  return status === 'fixed' ? 'done' : status === 'snoozed' ? 'snoozed' : status === 'dismissed' ? 'dismissed' : 'open'
}

// --- Needs attention <-> the findings-state hook (components/ds/useFindingState.js; docs/handoff/findings-state) ---------

/** Approvals and incidents keep their real state elsewhere: on the server these rows take only ack (and assign). */
const ELSEWHERE = /^(approval|pending-approvals|incident|open-incidents)/i
export const authoritativeElsewhere = (id) => ELSEWHERE.test(String(id ?? '').split(':')[0])

/** The server action for a client button ('done' | 'snoozed' | 'dismissed' | 'reopen' | 'ack'); null when none.
    Dismiss needs a reason (the confirm step asks for it); Done sends DONE_REASON. */
export function serverActionFor(status, { reason = '', now = Date.now() } = {}) {
  if (status === 'done') return { action: 'fix', opts: { reason: DONE_REASON } }
  if (status === 'snoozed') return { action: 'snooze', opts: { until: now + SNOOZE_MS } }
  if (status === 'dismissed') return String(reason).trim() ? { action: 'dismiss', opts: { reason: String(reason).trim() } } : null
  if (status === 'reopen') return { action: 'reopen', opts: {} }
  if (status === 'ack') return { action: 'ack', opts: {} }
  return null
}

/** Does this item's state live on the server? Only when the server answered, the key is valid and it was not skipped. */
export const onServer = (id, source, badKeys = []) => source === 'server' && validKey(id) && !(Array.isArray(badKeys) && badKeys.includes(id))

/** The state map partition() reads (ds/attention.js shape), with the server state winning for the keys it holds and the
    browser's own map for the rest (server unavailable, loading, or a skipped key). The server already applied its
    reopen rules, so a server close is stamped with the item's current evidence. */
export function mergedStateMap(items, local, server, source, badKeys = []) {
  const out = { ...(local && typeof local === 'object' ? local : {}) }
  if (source !== 'server' || !server || typeof server !== 'object') return out
  for (const i of Array.isArray(items) ? items : []) {
    if (!i || !onServer(i.id, source, badKeys) || !Object.prototype.hasOwnProperty.call(server, i.id)) continue
    const s = server[i.id] || {}
    const evidence = capEvidence(i.evidence ?? '')
    if (s.status === 'fixed') out[i.id] = { status: 'done', evidence }
    else if (s.status === 'dismissed') out[i.id] = { status: 'dismissed', evidence }
    else if (s.status === 'snoozed') out[i.id] = { status: 'snoozed', until: typeof s.until === 'number' ? s.until : 0, evidence }
    else delete out[i.id]   // open / acknowledged: on the list
  }
  return out
}
