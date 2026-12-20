// Pure model of the consolidated Users page (one page for local and shared mode). The server decides everything that matters
// (GET /api/admin/users rows, Rust's level per node in the access answers, the audit rows); this shapes rows for the table, the
// summary strip, the drawer and the New user dialog, and says why a control is off. No secret is ever read here.

export const KIND_LABEL = { person: 'Person', service: 'Service', agent: 'Agent' }
export const SOURCE_LABEL = { local: 'Local', sso: 'SSO', scim: 'SCIM', 'group-mapped': 'Group-mapped', oidc: 'OIDC', saml: 'SAML' }
export const KIND_OPTIONS = [['person', 'People'], ['service', 'Service accounts'], ['agent', 'Agents']]
export const STATUS_OPTIONS = [['active', 'Active'], ['disabled', 'Disabled']]
export const LIST_CAP = 500
/** The username rules the server enforces (a reserved prefix is a service or group id); checked here only to save a round trip. */
export const RESERVED = ['grp_', 'sp_', 'asset_', 'ws_', 'ccwt_', 'ccsp_', 'scim_']
export const NEW_PASSWORD_WARNING = 'Shown once. Copy it now and give it to the person over a private channel; it cannot be shown again.'

export const sourceLabel = s => SOURCE_LABEL[s] || (s ? s[0].toUpperCase() + s.slice(1) : 'Local')

const DAY = 86400000

/** "today", "3 days ago", "2 months ago", or "Never" for a missing time. */
export function ago(iso, now = Date.now()) {
  const t = iso ? Date.parse(iso) : NaN
  if (!Number.isFinite(t)) return 'Never'
  const d = Math.floor((now - t) / DAY)
  if (d < 1) return 'Today'
  if (d === 1) return 'Yesterday'
  if (d < 60) return `${d} days ago`
  return `${Math.floor(d / 30)} months ago`
}

/** Table rows from GET /api/admin/users: the server's fields plus the text the table shows and the keys it sorts and filters on. */
export function userRows(list, now = Date.now()) {
  return (list || []).map(u => ({
    id: u.id, name: u.name || u.id, kind: u.kind || 'person', kindLabel: KIND_LABEL[u.kind] || u.kind || 'Person',
    role: u.role || '', source: u.source || 'local', sourceLabel: sourceLabel(u.source), managed: !!u.managed, local: !!u.local,
    status: u.active ? 'active' : 'disabled', last_sign_in: u.last_sign_in || null,
    lastText: u.kind && u.kind !== 'person' ? '—' : ago(u.last_sign_in, now),
    mfa: u.mfa === null || u.mfa === undefined ? null : !!u.mfa, mfaText: u.mfa === null || u.mfa === undefined ? '—' : (u.mfa ? 'On' : 'Off'),
    signedIn: u.kind && u.kind !== 'person' ? '' : (u.last_sign_in ? 'yes' : 'never'),
    credentials: Number(u.credentials) || 0, reaches: Number.isFinite(u.reaches) ? u.reaches : null, created_at: u.created_at || null,
  }))
}

/** The shape the role / deactivate / reset controls (accessView.js) take. */
export const personOf = r => ({ id: r.id, name: r.name, local: r.local && r.kind === 'person', role: r.role, status: r.status, managed: r.managed })

/** The strip on top: one chip per number the owner asks about. `truncated`: the list was cut at LIST_CAP. */
export function stripChips(s, truncated = false) {
  if (!s) return []
  const chips = [
    { key: 'total', text: `${s.people} ${s.people === 1 ? 'person' : 'people'}${s.service ? ` + ${s.service} service` : ''}`, title: 'People, and service accounts and agents' },
    { key: 'active', text: `${s.active} active` },
    { key: 'disabled', text: `${s.disabled} disabled`, tone: s.disabled ? 'warn' : '' },
    { key: 'admins', text: `${s.admins} ${s.admins === 1 ? 'admin' : 'admins'}`, title: 'Active accounts with the admin role' },
    { key: 'nomfa', text: `${s.without_mfa} without MFA`, tone: s.without_mfa ? 'warn' : '', title: 'Active local accounts that have not set up a second factor' },
    { key: 'never', text: `${s.never_signed_in} never signed in`, title: 'Local accounts with no recorded sign-in' },
    { key: 'managed', text: `${s.local_managed} locally managed · ${s.idp_managed} by the IdP`, title: 'Locally managed: the role is set here. By the IdP: the role comes from a group mapping or the provider made the account' },
  ]
  if (truncated) chips.push({ key: 'truncated', text: `First ${LIST_CAP} shown`, tone: 'warn', title: `The list is cut at ${LIST_CAP} rows; search to find the rest` })
  return chips
}

/** Select options for a filter from the rows: [{value, label}] sorted. */
export function optionsOf(rows, key, label = v => v) {
  return [...new Set((rows || []).map(r => r[key]).filter(Boolean))].sort().map(v => ({ value: v, label: label(v) }))
}

/** The reach cell: a number, a pending mark while the lazy per-row answer loads, or a dash when it cannot be known. */
export function reachText(r, lazy) {
  const n = r.reaches !== null ? r.reaches : (lazy && lazy[r.id] !== undefined ? lazy[r.id] : undefined)
  if (r.kind !== 'person') return '—'
  if (n === undefined) return '…'
  if (n === null) return '—'
  return `${n} ${n === 1 ? 'namespace' : 'namespaces'}`
}

/** The table's Reaches cell: the number of namespaces, a pending mark, or a dash. */
export function reachCell(r, lazy) {
  const t = reachText(r, lazy)
  return t === '…' || t === '—' ? t : t.split(' ')[0]
}

/** Why a username cannot be created (empty text: it can). */
export function newUserError(username, role, roles) {
  const n = String(username || '').trim()
  if (!n) return 'Enter a username'
  if (n.length > 64 || !/^[A-Za-z0-9_.@-]+$/.test(n)) return 'Use letters, digits and . _ @ - (up to 64)'
  if (RESERVED.some(p => n.startsWith(p))) return `A username may not start with ${RESERVED.join(', ')}`
  if (!(roles || []).includes(role)) return 'Pick a role'
  return ''
}

const ACTIONS = {
  user_create: 'Account created', user_delete: 'Account deleted', user_password_reset: 'Password reset',
  mfa_reset: 'MFA reset', mfa_enrolled: 'MFA set up',
}

function updateText(d) {
  const bits = []
  if (d.role) bits.push(`role set to ${d.role}`)
  if (d.active === 'false' || d.active === false) bits.push('deactivated')
  if (d.active === 'true' || d.active === true) bits.push('reactivated')
  return bits.length ? bits.join(', ') : 'changed'
}

/** One sentence per audit row about the account (direction about) or by it (direction by). */
export function historyLines(rows) {
  return (rows || []).map(r => {
    const d = r.detail || {}
    const by = r.direction === 'by'
    let what
    if (r.action === 'user_update') {
      const bits = updateText(d)
      what = by ? `${bits[0].toUpperCase()}${bits.slice(1)} ${r.subject}`.replace(/^Role set to (\S+) (.*)$/, 'Set the role of $2 to $1') : `Account ${bits}`
    } else {
      what = ACTIONS[r.action] || r.action
      if (r.action === 'user_create' && d.role) what += ` as ${d.role}`
      if (by) what += ` for ${r.subject}`
    }
    if (r.stage === 'requested') what += ' (requested)'
    return { id: r.id, when: String(r.when || '').slice(0, 16).replace('T', ' '), actor: r.actor, text: what, direction: r.direction }
  })
}

const LEVEL_ORDER = ['manage', 'content', 'read', 'browse']
const KIND_ORDER = ['org', 'catalog', 'namespace']

/** The access answer's nodes: the ones the account reaches (strongest first) and how many it does not. */
export function accessRows(nodes) {
  const all = nodes || []
  const reached = all.filter(n => n.level && n.level !== 'none')
    .sort((a, b) => (LEVEL_ORDER.indexOf(a.level) - LEVEL_ORDER.indexOf(b.level)) || (KIND_ORDER.indexOf(a.kind) - KIND_ORDER.indexOf(b.kind)) || String(a.name).localeCompare(String(b.name)))
  return { reached, unreached: all.length - reached.length, namespaces: reached.filter(n => n.kind === 'namespace').length }
}

/** The line under the drawer's access heading. */
export function accessLine(a) {
  if (!a) return ''
  const nodes = n => `${n} ${n === 1 ? 'node' : 'nodes'}`
  if (!a.reached.length) return a.unreached ? `Reaches nothing (${nodes(a.unreached)} checked).` : 'No catalog nodes yet.'
  return `Reaches ${a.namespaces} ${a.namespaces === 1 ? 'namespace' : 'namespaces'}${a.unreached ? `; ${a.unreached === 1 ? '1 node is' : `${a.unreached} nodes are`} out of reach` : ''}.`
}

/** The instance-wide keys a local install may have: their presence only, never a value. */
export function instanceKeyLines(instance) {
  const i = instance || {}
  const out = []
  if (i.api_key) out.push('A dashboard API key is set for this install (admin role, not tied to a person)')
  if (i.push_token) out.push('A push token is set for this install (can send events only)')
  return out
}
