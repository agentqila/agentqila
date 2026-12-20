// Where the workspace shell (workspace switcher, /w/<ws>/* and /account/* pages) is on. Pure functions over the catalog
// context (GET /api/catalog/context), so node --test covers them without a browser.
//
// shared mode: always. local mode: only when the server says so (`workspace_ui: true`, i.e. CC_LOCAL_WORKSPACES is not off).
// An older server has no such field, so the flag reads as off and the dashboard behaves exactly as before (LegacyApp).

/** True when the workspace shell is on: shared mode, or local mode with `workspace_ui === true`. */
export function workspaceShellOn(ctx) {
  if (!ctx || typeof ctx !== 'object') return false
  if (ctx.mode === 'shared') return true
  return ctx.mode === 'local' && ctx.workspace_ui === true
}

/** True for a local install that has the workspace shell (one organization, local accounts, any number of workspaces). */
export function localWorkspacesOn(ctx) {
  return !!ctx && typeof ctx === 'object' && ctx.mode === 'local' && ctx.workspace_ui === true
}

/** True when GET /api/workspaces must be read: the same condition as the shell. */
export function loadsWorkspaces(ctx) {
  return workspaceShellOn(ctx)
}

export const LOCAL_BANNER = 'Local install: workspaces and departments organize and budget your work. They are not a security boundary: one administrator sees everything.'

const TOKENS_BASE = 'The proxy attributes each request to a workspace: the workspace of its token, else the workspace its client profile is mapped to, else the Default workspace.'
export const LOCAL_TOKENS_NOTE = TOKENS_BASE
// The tokens note with the install's enforcement (instance setting CC_LOCAL_TOKEN_ENFORCEMENT, from GET /api/w/{ws}/attribution).
export function tokensNoteFor(enforcement) {
  if (enforcement === 'require_token') return `${TOKENS_BASE} Requests without a token are refused (401); change this under Settings, Requests without a workspace token.`
  if (enforcement === 'attribute_only') return `${TOKENS_BASE} Requests without a token are still served; an administrator can require tokens under Settings, Requests without a workspace token.`
  return TOKENS_BASE
}

// The specific reasons a route is shared-only (the `code` of the 404; see python workspace_mode.SHARED_ONLY_REASONS).
export const SHARED_ONLY_COPY = {
  needs_identity_provider: {
    title: 'Identity providers are a shared-mode feature',
    body: 'Sign-in through an identity provider (SSO) is managed in shared mode. This install signs in with local accounts.',
  },
  needs_hosted_control_plane: {
    title: 'Needs a hosted control plane',
    body: 'Connectors and gateways need a hosted control plane (shared mode).',
  },
  single_user_install: {
    title: 'Needs workspaces',
    body: 'Applications and projects need workspaces: use a shared install, or switch workspaces on for this local install.',
  },
  needs_multiple_organizations: {
    title: 'Needs more than one organization',
    body: 'More than one organization needs shared mode. This install has one organization.',
  },
  workspaces_switched_off: {
    title: 'Workspaces are switched off',
    body: 'Workspaces are switched off on this install (CC_LOCAL_WORKSPACES=off).',
    how: 'To turn them on, remove CC_LOCAL_WORKSPACES=off from the environment of the dashboard (or set it to on) and restart it.',
  },
}

export const SHARED_ONLY_CODES = Object.keys(SHARED_ONLY_COPY)

/** {title, body, how?} for a refusal code; an unknown code shows the server's own `reason` sentence, else a plain default. */
export function sharedOnlyCopy(code, reason) {
  const hit = Object.prototype.hasOwnProperty.call(SHARED_ONLY_COPY, code) ? SHARED_ONLY_COPY[code] : null
  if (hit) return hit
  return { title: 'Not available on this install', body: (typeof reason === 'string' && reason) || 'This page needs a shared install.' }
}

/** The shared-only refusal in an error answer, as {code, reason}, or null. The body is `{error, code, reason}` (the legacy
 * `error` text is kept) or `{error: <code>, reason}`; a 404 only. */
export function sharedOnlyFrom(status, body) {
  if (status !== 404 || !body || typeof body !== 'object') return null
  const code = SHARED_ONLY_CODES.includes(body.code) ? body.code : (SHARED_ONLY_CODES.includes(body.error) ? body.error : null)
  return code ? { code, reason: typeof body.reason === 'string' ? body.reason : '' } : null
}

// Pages whose backend answers a shared-only refusal on a local install: the read the page would start with, probed once by
// SharedOnlyGate. `{ws}` is the workspace id. A probe that answers anything but a shared-only 404 lets the page render.
export const LOCAL_PROBES = {
  accountIdentity: '/api/account/identity/settings',
  accountConnectors: '/api/account/connectors',
  accountGateways: '/api/account/gateways',
  accountDataPlane: '/api/account/dataplane',
  accountCapabilities: '/api/account/capmesh/status',
  accountAgents: '/api/account/a2a-agents',
  accountTools: '/api/account/tools',
  wsTools: '/api/w/{ws}/tools',
  wsAgents: '/api/w/{ws}/agents',
  wsProjects: '/api/w/{ws}/projects',
}

export function probeUrl(key, ws) {
  const url = LOCAL_PROBES[key]
  return url ? url.replace('{ws}', encodeURIComponent(ws || '')) : null
}

// The server's refusals of the workspace and department routes, as a sentence. The server's own `error` is a code; a code
// that is not listed is shown as the server sent it.
export const REFUSAL_WORDS = {
  default_workspace: 'The default workspace can never be archived or deleted.',
  account_only: 'Only the administrator of this install may do this (403 account_only).',
  workspace_not_found: 'That workspace does not exist, or your account is not a member of it.',
  last_workspace_admin: 'A workspace needs at least one administrator: appoint another one first.',
  not_archived: 'Archive the workspace before deleting it.',
  confirm_mismatch: 'The name you typed does not match the workspace name.',
  has_applications: 'The workspace still has applications: remove them first.',
  has_delegations: 'The workspace still has delegated administrators: remove them first.',
  single_workspace: 'This install is limited to a single workspace.',
  install_admin_required: 'This setting applies to the whole installation. Ask an installation administrator.',
  last_install_admin: 'The installation needs at least one installation administrator: name another one first.',
}

export function refusalWords(message) {
  return typeof message === 'string' && Object.prototype.hasOwnProperty.call(REFUSAL_WORDS, message) ? REFUSAL_WORDS[message] : message
}
