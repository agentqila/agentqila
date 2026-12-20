// The /device page's pure parts (aq login, RFC 8628): the code the person types or arrives with, and the approve call.
const CODE = /^[BCDFGHJKLMNPQRSTVWXZ]{4}-[BCDFGHJKLMNPQRSTVWXZ]{4}$/

// "bcdf ghjk", "BCDFGHJK" and "BCDF-GHJK" are the same code; anything else is not a code ('' when it cannot be one).
export function normalizeUserCode(raw) {
  const letters = String(raw ?? '').toUpperCase().replace(/[^A-Z]/g, '')
  if (letters.length !== 8) return ''
  const code = `${letters.slice(0, 4)}-${letters.slice(4)}`
  return CODE.test(code) ? code : ''
}

// The user code in a page's query string (?user_code=...), normalized.
export function codeFromSearch(search) {
  return normalizeUserCode(new URLSearchParams(search || '').get('user_code'))
}

// The body of POST /api/oauth/device/approve; null when it cannot be sent (no code, or approving with no workspace).
export function approveBody(userCode, workspaceId, approve) {
  const code = normalizeUserCode(userCode)
  if (!code) return null
  if (approve && !workspaceId) return null
  return approve ? { user_code: code, workspace_id: workspaceId, approve: true } : { user_code: code, approve: false }
}

// Only the workspaces I am a member of (an org admin's list can hold workspaces they are not in; the server would refuse them).
export function memberWorkspaces(workspaces) {
  return (workspaces || []).filter(w => w && w.id && w.ws_role)
}

// What approving grants, in words ("a workspace token": the lifetime is an org setting not exposed to members).
export function grantText(workspaces, workspaceId) {
  const w = (workspaces || []).find(x => x.id === workspaceId)
  return w ? `a Claude Code workspace token for ${w.name || w.id}` : ''
}
