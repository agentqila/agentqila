// Pure model of the workspace Members tab (access plan, phase B): the role dropdown, the last-admin lock, the transfer
// of ownership and the delete of an archived workspace. The server (Rust: cc_catalog::ws_roles) decides every one of
// these and sends the answer with each member row (`options`, `cap`, `capped`, `locked`); this module only shapes it
// and says why a control is off. A fixed-set field is a dropdown, never typed text.

export const WS_ROLES = ['admin', 'operator', 'viewer']
export const ROLE_HELP = {
  admin: 'Manages members, catalogs and tokens of the workspace',
  operator: 'Works in the workspace',
  viewer: 'Reads in the workspace',
}
export const LAST_ADMIN_REASON = 'This is the last workspace admin: make another admin first, or transfer ownership'

const REFUSALS = {
  above_org_role: 'Above the organization role of this person',
  last_workspace_admin: LAST_ADMIN_REASON,
  same_principal: 'Choose someone other than yourself',
  default_workspace: 'The default workspace can never be deleted',
  not_archived: 'Archive the workspace first; only an archived workspace can be deleted',
  confirm_mismatch: 'The typed name does not match the workspace name',
  has_applications: 'The workspace still has applications; remove them first',
  has_delegations: 'Delegations still name this workspace; revoke them first',
  audit_unavailable: 'The audit log could not be written, so nothing was changed',
}

/** A readable sentence for a server refusal (its `reason` or `error` code); the code itself when unknown. */
export function refusalText(code) {
  return REFUSALS[code] || String(code || 'refused')
}

/** Why an option is off: the cap the org role sets, else the server's reason. */
function optionReason(o, m) {
  if (o.reason === 'above_org_role') {
    return m && m.cap ? `Above the organization role${m.org_role ? ` ${m.org_role}` : ''}: at most ${m.cap}` : refusalText(o.reason)
  }
  return refusalText(o.reason)
}

/** The server's stored role as the dropdown shows it: the legacy `user` is `operator`. */
export const normRole = r => (r === 'user' ? 'operator' : r)

/**
 * The dropdown of one member row: `{kind, options, value, note, reason, disabled}`.
 *  - kind: 'select' (editable), 'locked' (a select that is disabled, with a reason), 'text' (read-only).
 *  - options: `[{value, label, disabled, reason}]`, the fixed set strongest first, each disabled by the server's cap.
 *  - note: the capped explanation ("stored admin, in effect viewer"), or ''.
 */
export function roleControl(m, canManage) {
  const value = normRole(m.ws_role)
  const server = Array.isArray(m.options) ? m.options : []
  const options = WS_ROLES.map(r => {
    const o = server.find(x => x.role === r)
    const off = !!o && o.allowed === false
    return { value: r, label: r, disabled: off, reason: off ? optionReason(o, m) : ROLE_HELP[r] }
  })
  const note = m.capped ? `Stored ${value}, in effect ${m.effective_role || m.cap || 'lower'}: the organization role caps it` : ''
  if (!canManage || m.via) return { kind: 'text', options, value, note, reason: m.via ? 'Held through a group' : '', disabled: true }
  if (m.locked) return { kind: 'locked', options, value, note, reason: refusalText(m.locked), disabled: true }
  return { kind: 'select', options, value, note, reason: '', disabled: false }
}

/** {disabled, reason} of the Remove button of a member row. */
export function removeControl(m) {
  if (m.via) return { disabled: true, reason: 'Held through a group' }
  if (m.locked) return { disabled: true, reason: refusalText(m.locked) }
  return { disabled: false, reason: '' }
}

/**
 * The people ownership can go to: `[{value, label, disabled, reason}]` over the direct members that are people or
 * service principals (not agents, not the caller). Whoever the org role would not allow as admin is listed disabled
 * with the reason, so the cap is visible.
 */
export function transferTargets(members, me) {
  return (members || []).filter(m => !m.via && m.principal_id !== me && m.kind !== 'agent').map(m => {
    const adminOpt = (Array.isArray(m.options) ? m.options : []).find(o => o.role === 'admin')
    const off = !!adminOpt && adminOpt.allowed === false
    return { value: m.principal_id, label: `${m.display_name || m.principal_id}${m.kind === 'group' ? ' (group)' : ''}`,
      disabled: off, reason: off ? optionReason(adminOpt, m) : '' }
  })
}

/** Whether the current admin is told they will step down: they are an admin member of the workspace. */
export function stepsDown(members, me) {
  return (members || []).some(m => !m.via && m.principal_id === me && normRole(m.ws_role) === 'admin')
}

/** {visible, disabled, reason} of the Delete workspace control. Only an archived workspace; never the default one. */
export function deleteControl(ws) {
  if (!ws) return { visible: false, disabled: true, reason: '' }
  if (ws.id === 'ws_default') return { visible: true, disabled: true, reason: refusalText('default_workspace') }
  if (ws.status !== 'archived') return { visible: true, disabled: true, reason: refusalText('not_archived') }
  return { visible: true, disabled: false, reason: '' }
}

/** The typed confirmation matches the workspace name exactly (no trimming: the server compares exactly). */
export const confirmMatches = (ws, typed) => !!ws && typeof typed === 'string' && typed !== '' && typed === ws.name
