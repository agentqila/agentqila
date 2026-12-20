// Pure model of the Users page, the per-person effective-access view and the role matrix (Phase A of the access plan).
// The server (Rust registry + GET /api/account/users/{id}/access, /api/account/roles) is the authority; this only shapes
// rows and says why a control is off. Nothing here reads a secret: credential rows are a fixed whitelist of columns.

const FIXED_ROLES = ['admin', 'operator', 'viewer', 'custodian']
const KIND_LABEL = { service_principal: 'Service principal', workspace_token: 'Workspace token', device_login: 'Device login', api_key: 'API key' }
const GROUP_LABEL = { dashboard: 'Dashboard', org: 'Organization', namespace: 'Namespace' }
const GROUP_ORDER = ['Dashboard', 'Organization', 'Namespace']
const groupName = k => GROUP_LABEL[k] || (k ? k[0].toUpperCase() + k.slice(1) : 'Other')
const rank = g => (GROUP_ORDER.indexOf(g) < 0 ? 9 : GROUP_ORDER.indexOf(g))
const orderGroups = names => [...names].sort((a, b) => rank(a) - rank(b) || a.localeCompare(b))
const LAST_ADMIN = 'This is the last active admin; make another admin first'

/** People: every local account, plus the principals no local account explains (people the identity provider made). */
export function mergePeople(users, principals) {
  const byId = new Map((principals || []).map(p => [p.id, p]))
  const rows = (users || []).map(u => {
    const p = byId.get(u.username)
    const or = (p && p.org_role) || null
    // managed: the server's decision (GET /api/auth/users org_role_managed, or the principal's org_role.managed); the
    // role the group mapping gives is then the one shown.
    const managed = !!(u.org_role_managed || (or && or.managed))
    return { id: u.username, name: (p && (p.display_name || p.name)) || u.username, local: true,
      role: (managed && or && or.role) || u.role || '',
      status: u.active ? 'active' : 'disabled', last_login: u.last_login || null, managed }
  })
  const local = new Set(rows.map(r => r.id))
  for (const p of principals || []) {
    if ((p.kind && p.kind !== 'user') || local.has(p.id)) continue
    const or = p.org_role || null
    rows.push({ id: p.id, name: p.display_name || p.id, local: false, role: (or && or.role) || '',
      status: p.status === 'disabled' ? 'disabled' : 'active', last_login: null, managed: !!(or && or.managed) })
  }
  return rows
}

/** The roles an admin may pick: the registry's, else the fixed set (the pusher role is never assignable). */
export function roleChoices(matrix) {
  const r = matrix && Array.isArray(matrix.roles) ? matrix.roles.map(x => x.role).filter(x => x && x !== 'pusher') : []
  return r.length ? r : FIXED_ROLES.slice()
}

const isLastAdmin = (p, people) => p.role === 'admin' && p.status === 'active'
  && !(people || []).some(o => o.id !== p.id && o.local && o.role === 'admin' && o.status === 'active')

/** {disabled, reason} of the role dropdown of one person. */
export function roleControl(p, people) {
  if (p.managed) return { disabled: true, reason: 'Managed by IdP: change the group mapping, not the person' }
  if (!p.local) return { disabled: true, reason: 'Only local accounts have a role set here; an identity provider person gets it from a group mapping' }
  if (isLastAdmin(p, people)) return { disabled: true, reason: LAST_ADMIN }
  return { disabled: false, reason: '' }
}

/** {label, disabled, reason, next} of the deactivate / reactivate button. next: the `active` value to send. */
export function activeControl(p, people) {
  if (!p.local) return { label: p.status === 'active' ? 'Deactivate' : 'Reactivate', disabled: true, reason: 'Managed by the identity provider', next: p.status !== 'active' }
  if (p.status !== 'active') return { label: 'Reactivate', disabled: false, reason: '', next: true }
  if (isLastAdmin(p, people)) return { label: 'Deactivate', disabled: true, reason: LAST_ADMIN, next: false }
  return { label: 'Deactivate', disabled: false, reason: '', next: false }
}

/** {visible, label, reason} of the Reset password control: only an org admin sees it, and only on a local account whose
 *  sign-in is not the identity provider's (a managed or IdP-made person has no local password to reset). */
export function resetControl(p, viewerIsAdmin) {
  const visible = !!viewerIsAdmin && !!p.local && !p.managed
  return { visible, label: 'Reset password', reason: visible ? '' : 'Only local accounts have a password here' }
}

/** What the one-time password box says; the password itself is only ever in the response, never kept past the dialog. */
export const RESET_WARNING = 'Shown once. Copy it now and give it to the person over a private channel; it cannot be shown again.'

/** Action ids grouped by resource kind (the registry rows say the kind); an id the registry does not know goes under Other. */
export function groupActions(ids, defs) {
  const kindOf = new Map((defs || []).map(d => [d.id, d.kind]))
  const by = new Map()
  for (const id of [...(ids || [])].sort()) {
    const g = kindOf.has(id) ? groupName(kindOf.get(id)) : 'Other'
    if (!by.has(g)) by.set(g, [])
    by.get(g).push(id)
  }
  return orderGroups(by.keys()).map(group => ({ group, ids: by.get(group) }))
}

/** Where a role came from, in words. */
export function sourceText(source) {
  const s = String(source || '')
  if (!s || s === 'manual') return 'assigned directly'
  if (s.startsWith('group:')) return `via group ${s.slice(6)}`
  return s
}

export function nodeRows(nodes, defs) {
  return (nodes || []).map(n => ({
    id: n.id, kind: n.kind || '', name: n.name || n.id, parent: n.parent || '', role: n.role || '', source: sourceText(n.source),
    via: (n.via || []).map(v => ({ role: v.role, source: sourceText(v.source) })),
    groups: groupActions(n.actions, defs), grantedOn: n.granted_on || '',
    cappedNote: n.capped ? "Capped: the person's organization role limits what this grant can do" : '',
  }))
}

const day = iso => String(iso || '').slice(0, 10)

/** Credential rows: a fixed set of columns (a secret is never in the answer and never copied here). */
export function credentialRows(creds, now = Date.now()) {
  return (creds || []).map(c => {
    const exp = c.expires_at ? Date.parse(c.expires_at) : null
    const expired = c.status === 'expired' || (exp != null && exp < now)
    return { id: c.id, kind: c.kind, kindLabel: KIND_LABEL[c.kind] || c.kind || '', label: c.label || c.id, owner: c.owner || '', scope: c.scope || '',
      expires: !c.expires_at ? 'Never' : (expired ? `Expired ${day(c.expires_at)}` : day(c.expires_at)),
      lastUsed: c.last_used_at ? day(c.last_used_at) : 'Never used', status: expired ? 'expired' : (c.status || 'active') }
  })
}

/** The role matrix: roles as columns, actions grouped by kind with one-line summaries. */
export function matrixModel(resp) {
  if (!resp) return { roles: [], groups: [], delegated: [], delegatedRoles: [] }
  const roles = (resp.roles || []).map(r => ({ role: r.role, ceiling: r.ceiling, count: (r.permissions || []).length }))
  const held = Object.fromEntries((resp.roles || []).map(r => [r.role, new Set(r.permissions || [])]))
  const by = new Map()
  for (const a of resp.actions || []) {
    const g = groupName(a.kind)
    if (!by.has(g)) by.set(g, [])
    by.get(g).push({ id: a.id, summary: a.summary || '', cells: Object.fromEntries(roles.map(r => [r.role, held[r.role].has(a.id)])) })
  }
  return { roles, groups: orderGroups(by.keys()).map(group => ({ group, rows: by.get(group) })),
    delegated: resp.delegated_actions || [], delegatedRoles: resp.delegated_roles || [] }
}

export function errorText(e) {
  return (e && e.message) || 'The change failed'
}
