// Pure model of role-based views (spec 2.4, 2.5, 4): what the navigation and landing take from GET /api/me/view, and what the
// Roles page shows and sends. The server (Rust: view_resolve, role_rules) decides every rule; this module only filters, orders,
// groups and words what it sent. A fixed-set field is a dropdown or a multi-select built from the schema (GET
// /api/account/role-schema), never typed text.
//
// The view applies ONLY when the server says `role_views` and `restricted`: with the flag off, or for a person no custom role
// narrows, every function returns its input unchanged (same reference), so nothing in either shell changes.
import { NAV_PAGES, groupOfPath } from './navLayout.js'

export const PREVIEW_HEADER = 'X-CC-Preview-Role'

// ---------------------------------------------------------------- navigation

/** Does this view narrow the shell? (flag on and the person's role is narrower than their organization role, or a preview). */
export const viewApplies = (view) => !!view && view.ok !== false && view.role_views === true && view.restricted === true

const stripWs = (to) => String(to || '').replace(/^\/w\/[^/]+/, '') || '/'

/** The page key (navLayout NAV_PAGES) of a classic nav entry: its own `key`, else the page its path belongs to. */
export function pageKeyOf(item) {
  if (!item) return null
  if (item.key && NAV_PAGES[item.key]) return item.key
  const path = stripWs(item.to).replace(/[?#].*$/, '')
  if (path === '/account' || path.startsWith('/account/')) return 'account'
  const g = groupOfPath(path)
  return g ? g.key : null
}

/** Is a page open to this view (unlocked by the role's permissions and not hidden by its profile)? */
// Pages every role keeps whatever its view hides: the first-day page (Connect an agent) must never vanish from a narrowed role.
export const ALWAYS_SHOWN = ['connect']

export function pageShown(view, key) {
  if (!key) return false
  if (ALWAYS_SHOWN.includes(key)) return true
  const hidden = (view.nav && view.nav.hidden) || []
  const one = (k) => (view.pages || []).includes(k) && !hidden.includes(k)
  // the server still lists the R1 admin as its own page key ('r1-admin'); the dashboard has ONE Admin console now, shown when either is
  return key === 'account' ? one('account') || one('r1-admin') : one(key)
}

/** Classic sidebar sections kept for the view: an entry stays only when its page is shown. Unrestricted: the same array. */
export function filterSections(sections, view) {
  if (!viewApplies(view)) return sections
  return (sections || [])
    .map(s => ({ ...s, items: (s.items || []).filter(i => pageShown(view, pageKeyOf(i))) }))
    .filter(s => s.items.length)
}

/** The Account console's sections: none when the role does not unlock the Account console. Unrestricted: the same array. */
export function filterAccountSections(sections, view) {
  if (!viewApplies(view)) return sections
  if (!pageShown(view, 'account')) return []
  const hides = (i) => (i.tabs || []).some(t => t.navKey && !pageShown(view, t.navKey))
  return (sections || []).some(s => (s.items || []).some(hides)) ? sections.map(s => ({ ...s, items: (s.items || []).map(i => withShownTabs(i, view)) })) : sections
}

// A tab that stands for a dashboard page (`navKey`: the Workspaces row's Clients, Applications, Agents, Projects) follows that page's role-view key.
const withShownTabs = (item, view) => (item.tabs && item.tabs.some(t => t.navKey && !pageShown(view, t.navKey)) ? { ...item, tabs: item.tabs.filter(t => !t.navKey || pageShown(view, t.navKey)) } : item)

const withShownKids = (item, view) => ({ ...item, kids: (item.kids || []).map(k => withShownTabs(k, view)) })

/**
 * Modern groups for the view: only shown pages, groups in the profile's order, pinned items first inside their group (marked
 * `pinned`). Items keep their tabs. Unrestricted: the same array.
 */
export function applyViewToGroups(groups, view) {
  if (!viewApplies(view)) return groups
  const order = ((view.nav && view.nav.groups) || []).map(g => g.id)
  const itemOrder = new Map(((view.nav && view.nav.groups) || []).map(g => [g.id, (g.items || []).map(i => i.key)]))
  const pinned = (view.nav && view.nav.pinned) || []
  const out = []
  // A page a view lists under a group that no longer exists (Debug was a Build row, now Observe) is still shown, in the group that has it now.
  const known = new Set(groups.map(g => g.id))
  const orphanKeys = new Set([...itemOrder].filter(([id]) => !known.has(id)).flatMap(([, keys]) => keys))
  for (const g of groups) {
    const rank = itemOrder.get(g.id) || (orphanKeys.size ? [] : null)
    if (!rank) continue                                           // a group the view does not list: gone
    const listed = (k) => rank.includes(k) || orphanKeys.has(k)
    const items = g.items.filter(i => pageShown(view, i.key) && listed(i.key))
      .map(i => withShownTabs(withShownKids(i, view), view))
      .map(i => (pinned.includes(i.key) ? { ...i, pinned: true } : i))
    const at = (i) => (i.pinned ? pinned.indexOf(i.key) - 1000 : rank.indexOf(i.key))   // pinned first, in the pin order; then the view's order
    items.sort((a, b) => at(a) - at(b))
    if (items.length) out.push({ ...g, items })
  }
  return out.sort((a, b) => order.indexOf(a.id) - order.indexOf(b.id))
}

/**
 * Where `/` should send the person (the profile's landing page), or null: nothing to do when the view does not apply, the
 * landing is empty or the Overview itself. `ws` (shared mode) prefixes a workspace page.
 */
export function landingPath(view, ws = null) {
  if (!viewApplies(view) || !view.landing || view.landing === 'overview') return null
  if (view.landing === 'r1-admin') return '/admin'   // a server page key; the dashboard's one Admin console opens at /admin on a plain install
  const page = NAV_PAGES[view.landing]
  if (!page) return null
  if (view.landing === 'account') return '/account'
  let tail = page.paths[0] || null
  if (!tail) return null
  if (ws) {
    if (view.landing === 'control-tower') tail = '/monitor'
    return `/w/${ws}${tail === '/' ? '' : tail}`
  }
  return tail
}

// ---------------------------------------------------------------- stale sessions

/** Did the auth epoch move? (both known and different). The first value seen is not a change. */
export const epochChanged = (prev, next) => prev != null && prev !== '' && next != null && next !== '' && String(prev) !== String(next)

/** A 403 that means "your permission changed" (the server's one refusal vocabulary: capability_required, id only). */
export const isCapabilityRefusal = (status, body) => status === 403 && !!body && typeof body === 'object' && body.error === 'capability_required'

export const ACCESS_CHANGED = 'Your access changed'

// ---------------------------------------------------------------- preview

const PREVIEW_VALUE = /^[A-Za-z0-9_.-]{1,64}(;[A-Za-z0-9_.@-]{1,64})?$/

/** The header value for a previewed role id or preset (and an optional node), or '' when it is not a valid one. */
export function previewValue(role, node) {
  const v = node ? `${role};${node}` : String(role || '')
  return PREVIEW_VALUE.test(v) ? v : ''
}

/** The banner text of an honoured preview, or '' (nothing to show). */
export const previewBannerText = (view) => (view && view.preview && view.preview.honoured ? `Previewing ${view.preview.name || view.preview.role}` : '')

/** The preview of a list row or a person: a preset id for a built-in role, the role id for a custom one. */
export const previewTarget = (row) => (row ? { role: row.id, name: row.name } : null)

// ---------------------------------------------------------------- the Roles page: words

export const LEVEL_ORDER = ['org', 'department', 'workspace', 'application', 'agent', 'namespace']
export const LEVEL_LABEL = { org: 'Organization', department: 'Department', workspace: 'Workspace', application: 'Application', agent: 'Agent', namespace: 'Namespace' }
export const LEVEL_HELP = {
  org: 'Assigned on the organization: applies everywhere',
  department: 'Assigned on one department: applies to its workspaces',
  workspace: 'Assigned on one workspace',
  application: 'Assigned on one application',
  agent: 'Assigned on one agent',
  namespace: 'Assigned on one namespace (or a catalog above it)',
}
export const OWNER_KINDS = ['org', 'department', 'workspace']
export const OWNER_LABEL = { org: 'Organization', department: 'Department', workspace: 'Workspace' }
export const DENSITY_LABEL = { simple: 'Simple', full: 'Full' }

const RANK = { org: 0, department: 1, workspace: 2, application: 3, agent: 4 }
/** Mirrors cc_catalog custom_roles::fits (display only: the server checks again on save). */
export function levelFits(roleLevel, capLevel) {
  const r = RANK[roleLevel]
  const a = RANK[capLevel]
  if (r === 0) return true
  if (r === undefined) return capLevel === 'namespace'
  if (a === undefined) return false
  return a >= r
}
/** Which owners a level may have (mirrors role_rules owner_fits). */
export function ownerKindsFor(level) {
  const r = RANK[level]
  return OWNER_KINDS.filter(k => (k === 'org') || (k === 'department' && r !== undefined && r >= 1) || (k === 'workspace' && r !== undefined && r >= 2))
}

const REFUSALS = {
  invalid_name: 'The name is 3-64 characters: letters, digits, spaces, - or _, starting with a letter or digit',
  reserved_name: 'That name belongs to a built-in role',
  name_taken: 'Another role already has that name',
  invalid_level: 'Choose a level',
  empty_capabilities: 'Choose at least one permission',
  unknown_capability: 'That permission is not offered by this server',
  duplicate_capability: 'A permission is listed twice',
  missing_dependency: 'A permission needs another one that is not selected',
  conflicting_capabilities: 'Two selected permissions cannot be held together',
  above_level: 'A permission works above the level chosen for this role',
  owner_level_mismatch: 'The owner is narrower than the level of the role',
  invalid_owner: 'Choose who owns the role',
  org_roles_admin_only: 'Only an organization admin can create or change organization-owned roles',
  roles_manage_required: 'You need the Manage roles permission to do this',
  legacy_actions_org_admin_only: 'This role carries older actions that only an organization admin can change',
  escalation: 'You cannot give a permission you do not hold yourself',
  not_held_by_assigner: 'You cannot assign a role that gives permissions you do not hold',
  self_escalation: 'You cannot give yourself permissions you do not hold',
  outside_owner_scope: 'That node is outside the role\'s owner',
  last_org_admin: 'This would leave the organization with no one who can manage roles and users',
  last_workspace_admin: 'This would leave a workspace with no administrator',
  role_archived: 'This role is archived: restore it before assigning it',
  role_in_use: 'This role is still assigned: archive it instead, or remove its assignments first',
  level_locked: 'The level cannot change while the role is assigned',
  builtin_immutable: 'Built-in roles cannot be changed or deleted',
  version_conflict: 'Someone else saved this role first',
  landing_not_unlocked: 'The landing page is not unlocked by the chosen permissions',
  landing_hidden: 'The landing page is hidden in the navigation',
  profile_not_unlocked: 'The navigation names a page the chosen permissions do not unlock',
  invalid_density: 'Choose Simple or Full',
  invalid_profile: 'The experience settings are not valid',
  too_many_pinned: 'Pin at most six pages',
  audit_unavailable: 'The audit log could not be written, so nothing was changed',
  preview_read_only: 'Previewing a role is read-only: exit the preview to make changes',
}

/** A sentence for a refusal code, naming the permission or page it concerns when the server sent one (`extra`). */
export function refusalText(code, extra = {}) {
  const base = REFUSALS[code] || String(code || 'The change failed')
  const named = extra.capability || extra.workspace
  const needs = Array.isArray(extra.needs) && extra.needs.length ? ` (needs ${extra.needs.join(', ')})` : ''
  const withs = extra.with ? ` (with ${extra.with})` : ''
  return `${base}${named ? `: ${named}` : ''}${needs}${withs}`
}

/** The reason an option is greyed out, as a sentence. */
export const OPTION_REASONS = {
  not_held_by_you: 'You do not hold this permission, so you cannot give it',
  above_level: 'Works above the level chosen for this role',
  conflicts: 'Cannot be held together with a permission already chosen',
}

// ---------------------------------------------------------------- the Roles page: schema and rows

/** The capability catalogue as groups: `[{id, label, caps: [capability]}]` in the schema's group order. */
export function capabilityGroups(schema) {
  const caps = (schema && schema.capabilities) || []
  return ((schema && schema.groups) || []).map(g => ({ id: g.id, label: g.label, caps: caps.filter(c => c.group === g.id) }))
    .filter(g => g.caps.length)
}

/** The nav pages every role sees whatever it holds: surfaces the schema lists that no capability claims. */
export function alwaysPages(schema) {
  const claimed = new Set(((schema && schema.capabilities) || []).flatMap(c => c.surfaces || []))
  return [...new Set(((schema && schema.surfaces) || []).filter(s => s.startsWith('nav:') && !claimed.has(s)).map(s => s.slice(4)))]
}

/** The pages a set of capabilities unlocks (what profile fields may name). */
export function unlockedPages(schema, capIds) {
  const set = new Set(capIds || [])
  const out = new Set(alwaysPages(schema))
  for (const c of (schema && schema.capabilities) || []) if (set.has(c.id)) for (const s of c.surfaces || []) if (s.startsWith('nav:')) out.add(s.slice(4))
  return Object.keys(NAV_PAGES).filter(k => out.has(k))
}

/** The pages of the schema as options: `[{value, label}]`. */
export const pageOptions = (keys) => (keys || []).map(k => ({ value: k, label: (NAV_PAGES[k] || {}).label || k }))

/** The multi-select options of a profile list field, from the pages unlocked. */
export function profileOptions(schema, capIds) {
  const pages = unlockedPages(schema, capIds)
  const groups = ((schema && schema.groups) || []).map(g => ({ value: g.id, label: g.label }))
  return { pages: pageOptions(pages), groups, density: ((schema && schema.density) || ['simple', 'full']).map(d => ({ value: d, label: DENSITY_LABEL[d] || d })), maxPinned: (schema && schema.profile && schema.profile.max_pinned) || 6 }
}

/** The capabilities a viewer holds, for greying: an organization admin holds every one (null = no limit). */
export function heldBy(view) {
  if (!view) return null
  if (view.org_role === 'admin' && !view.preview) return null
  return new Set(view.capabilities || [])
}

/** The selected set after toggling `id`: turning one on adds what it needs; turning one off removes what needs it. */
export function toggleCapability(schema, selected, id, on) {
  const byId = new Map(((schema && schema.capabilities) || []).map(c => [c.id, c]))
  const set = new Set(selected)
  if (on) {
    const add = (cid) => {
      if (set.has(cid) || !byId.has(cid)) return
      set.add(cid)
      for (const n of byId.get(cid).needs || []) add(n)
    }
    add(id)
  } else {
    const drop = (cid) => {
      if (!set.delete(cid)) return
      for (const c of byId.values()) if ((c.needs || []).includes(cid)) drop(c.id)
    }
    drop(id)
  }
  return [...byId.keys()].filter(k => set.has(k))
}

/**
 * The editor's permission groups: `[{id, label, rows: [{id, summary, sensitive, checked, disabled, reason, reasonText, needs}]}]`.
 * A permission is greyed with the reason when the viewer does not hold it (`held`, from heldBy), when it works above the chosen
 * level, or when it conflicts with a chosen one. A checked permission is never disabled (so it can be removed).
 */
export function editorGroups(schema, draft, held = null) {
  const chosen = new Set(draft.capabilities)
  const byId = new Map(((schema && schema.capabilities) || []).map(c => [c.id, c]))
  const conflicting = (c) => (c.conflicts || []).some(x => chosen.has(x))
  return capabilityGroups(schema).map(g => ({
    id: g.id, label: g.label,
    rows: g.caps.map(c => {
      const checked = chosen.has(c.id)
      let reason = ''
      if (!checked) {
        if (held && !held.has(c.id)) reason = 'not_held_by_you'
        else if (!levelFits(draft.level, c.min_level)) reason = 'above_level'
        else if (conflicting(c)) reason = 'conflicts'
      }
      return { id: c.id, summary: c.summary, sensitive: c.tier === 'sensitive', checked, disabled: !!reason, reason, reasonText: OPTION_REASONS[reason] || '',
        needs: (c.needs || []).filter(n => byId.has(n)) }
    }),
  })).filter(g => g.rows.length)
}

const capCount = (r) => (r.capabilities || []).length

/**
 * The list rows: presets (read-only) then custom roles. `users` for a custom role is its assignment count; a preset's is
 * unknown here (people hold it through their organization role) and shows as a dash.
 */
export function roleRows(presets, roles) {
  const p = (presets || []).map(x => ({
    id: x.id, kind: 'preset', name: x.name, description: x.summary || '', owner: 'Built in', level: x.level, levelLabel: LEVEL_LABEL[x.level] || x.level,
    version: null, caps: capCount(x), users: null, usersText: '—', status: 'preset', canEdit: false, canDelete: false, deleteReason: 'Built-in roles cannot be deleted',
    capabilities: x.capabilities || [],
  }))
  const c = (roles || []).map(r => {
    const used = Number(r.assignments) || 0
    return {
      id: r.id, kind: 'custom', name: r.name, description: r.description || '', owner: ownerLabel(r.owner), level: r.level, levelLabel: LEVEL_LABEL[r.level] || r.level,
      version: r.version, caps: capCount(r), users: used, usersText: String(used), status: r.status || 'active',
      canEdit: (r.status || 'active') === 'active', canDelete: used === 0, deleteReason: used ? 'Still assigned: archive it instead' : '',
      capabilities: r.capabilities || [], legacy: (r.legacy_actions || []).length,
    }
  })
  return [...p, ...c]
}

export function ownerLabel(owner) {
  if (!owner || !owner.kind) return 'Organization'
  return owner.kind === 'org' ? 'Organization' : `${OWNER_LABEL[owner.kind] || owner.kind}: ${owner.name || owner.id}`
}

// ---------------------------------------------------------------- drafts, diff, effects

const emptyProfile = () => ({ landing: '', density: '', dashboard: '', nav: { groups: [], pinned: [], hidden: [] } })

const normProfile = (p) => {
  const n = (p && p.nav) || {}
  return { landing: (p && p.landing) || '', density: (p && p.density) || '', dashboard: (p && p.dashboard) || '',
    nav: { groups: [...(n.groups || [])], pinned: [...(n.pinned || [])], hidden: [...(n.hidden || [])] } }
}

export function emptyDraft() {
  return { id: '', name: '', description: '', level: 'org', owner: { kind: 'org', id: '' }, capabilities: [], profile: emptyProfile(), version: null, legacy: 0 }
}

export function draftFromRole(role) {
  return { id: role.id, name: role.name, description: role.description || '', level: role.level, owner: { kind: (role.owner && role.owner.kind) || 'org', id: (role.owner && role.owner.id) || '' },
    capabilities: [...(role.capabilities || [])], profile: normProfile(role.profile), version: role.version || null, legacy: (role.legacy_actions || []).length }
}

/** A new draft from a preset (create-from-preset) or a copy of a custom role (duplicate): same permissions, a fresh name, no id. */
export function draftFromTemplate(row) {
  return { ...emptyDraft(), name: `${row.name} copy`.slice(0, 64), description: row.description || '', level: row.level, capabilities: [...(row.capabilities || [])],
    profile: row.profile ? normProfile(row.profile) : emptyProfile() }
}

const cleanProfile = (p) => {
  const out = {}
  if (p.landing) out.landing = p.landing
  if (p.density) out.density = p.density
  if (p.dashboard) out.dashboard = p.dashboard
  const nav = {}
  if (p.nav.groups.length) nav.groups = p.nav.groups
  if (p.nav.pinned.length) nav.pinned = p.nav.pinned
  if (p.nav.hidden.length) nav.hidden = p.nav.hidden
  if (Object.keys(nav).length) out.nav = nav
  return out
}

/** The request body (v2) of a draft: the permissions (never actions), owner, profile, and the version it was edited from. */
export function roleBodyV2(d, note = '') {
  const body = { name: d.name.trim(), description: d.description.trim(), level: d.level, capabilities: [...d.capabilities], profile: cleanProfile(d.profile) }
  if (d.owner && d.owner.kind) body.owner = d.owner.kind === 'org' ? { kind: 'org', id: d.owner.id || '' } : { kind: d.owner.kind, id: d.owner.id }
  if (d.id && d.version) body.expected_version = d.version
  if (note) body.note = note.slice(0, 200)
  return body
}

/** Why the draft cannot be saved yet (what the page can say before asking the server), or ''. */
export function draftProblem(d) {
  if (!d.name.trim()) return 'Give the role a name'
  if (!d.capabilities.length) return 'Choose at least one permission'
  if (d.owner && d.owner.kind && d.owner.kind !== 'org' && !d.owner.id) return `Choose the ${(OWNER_LABEL[d.owner.kind] || 'owner').toLowerCase()} that owns the role`
  return ''
}

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b)

/**
 * What changed between the saved draft and the edited one: permissions added and removed, profile fields before to after, and
 * whether anything changed at all.
 */
export function diffDraft(saved, draft) {
  const added = draft.capabilities.filter(c => !saved.capabilities.includes(c))
  const removed = saved.capabilities.filter(c => !draft.capabilities.includes(c))
  const profile = []
  const field = (label, before, after) => { if (!same(before, after)) profile.push({ field: label, before, after }) }
  field('Landing page', saved.profile.landing, draft.profile.landing)
  field('Density', saved.profile.density, draft.profile.density)
  field('Dashboard', saved.profile.dashboard, draft.profile.dashboard)
  field('Groups shown', saved.profile.nav.groups, draft.profile.nav.groups)
  field('Pinned pages', saved.profile.nav.pinned, draft.profile.nav.pinned)
  field('Hidden pages', saved.profile.nav.hidden, draft.profile.nav.hidden)
  const meta = []
  if (saved.name !== draft.name) meta.push('Name')
  if (saved.description !== draft.description) meta.push('Description')
  if (saved.level !== draft.level) meta.push('Level')
  if (!same(saved.owner, draft.owner)) meta.push('Owner')
  return { added, removed, profile, meta, dirty: !!(added.length || removed.length || profile.length || meta.length) }
}

/** Profile fields that name a page the new permissions no longer unlock: `[{field, page}]` (the server refuses these on save). */
export function profileConflicts(schema, draft) {
  const open = new Set(unlockedPages(schema, draft.capabilities))
  const out = []
  if (draft.profile.landing && !open.has(draft.profile.landing)) out.push({ field: 'Landing page', page: draft.profile.landing })
  for (const k of ['pinned', 'hidden']) for (const p of draft.profile.nav[k]) if (!open.has(p)) out.push({ field: k === 'pinned' ? 'Pinned pages' : 'Hidden pages', page: p })
  return out
}

const countText = (n, one, many) => `${n} ${n === 1 ? one : many}`

/**
 * The effects summary from the server's dry run (`impact`: users_affected, lost, gained, landing_changed, lockout) as lines:
 * "7 people affected", "4 lose cost.view_totals", "3 gain incidents.view", "1 lands on a different page".
 */
export function effectLines(impact) {
  if (!impact) return []
  const lines = []
  lines.push(impact.users_affected ? `${countText(impact.users_affected, 'person', 'people')} affected` : 'No one is affected today')
  for (const [cap, n] of Object.entries(impact.lost || {})) lines.push(`${n} lose ${cap}`)
  for (const [cap, n] of Object.entries(impact.gained || {})) lines.push(`${n} gain ${cap}`)
  if (impact.landing_changed) lines.push(`${countText(impact.landing_changed, 'person lands', 'people land')} on a different page`)
  if (impact.lockout && impact.lockout.allowed === false) lines.push(`Refused: ${refusalText(impact.lockout.reason, impact.lockout)}`)
  return lines
}

/** Without a server answer yet: the holders the role has, the only thing known on the page. */
export const estimateLine = (users) => (users ? `${countText(users, 'person holds', 'people hold')} this role; the server will say exactly who is affected` : 'No one holds this role yet')

// ---------------------------------------------------------------- matrix, history

/**
 * The matrix: rows = permissions by group, columns = the chosen roles (presets and customs). A cell is `granted`, `via` (held
 * only because a granted permission needs it) or `none`. `editable`: the role is a custom active one.
 */
export function matrixModel(schema, rows, columnIds) {
  const cols = columnIds.map(id => rows.find(r => r.id === id)).filter(Boolean)
  const byId = new Map(((schema && schema.capabilities) || []).map(c => [c.id, c]))
  const via = (set) => {
    const out = new Set()
    const walk = (id) => { for (const n of (byId.get(id) || {}).needs || []) if (!set.has(n) && !out.has(n)) { out.add(n); walk(n) } }
    for (const id of set) walk(id)
    return out
  }
  const held = cols.map(c => { const set = new Set(c.capabilities); return { set, via: via(set) } })
  return {
    columns: cols.map(c => ({ id: c.id, name: c.name, users: c.usersText, editable: c.kind === 'custom' && c.canEdit })),
    groups: capabilityGroups(schema).map(g => ({ id: g.id, label: g.label, rows: g.caps.map(cap => ({
      id: cap.id, summary: cap.summary, sensitive: cap.tier === 'sensitive',
      cells: cols.map((c, i) => ({ role: c.id, state: held[i].set.has(cap.id) ? 'granted' : (held[i].via.has(cap.id) ? 'via' : 'none'),
        editable: c.kind === 'custom' && c.canEdit, reason: c.kind === 'preset' ? 'Built-in roles cannot be changed' : (c.canEdit ? '' : 'An archived role cannot be changed') })),
    })) })),
  }
}

export const CELL_TEXT = { granted: 'Granted', via: 'Granted through a permission that needs it', none: 'Not granted' }

/** The history rows (newest first), each with what it added and removed against the one before (the server computed `changes`). */
export function historyRows(versions, current) {
  return (versions || []).map(v => ({
    version: v.version, by: v.saved_by || '', at: v.saved_at ? String(v.saved_at).slice(0, 16).replace('T', ' ') : '', note: v.note || '',
    added: (v.changes && v.changes.capabilities_added) || [], removed: (v.changes && v.changes.capabilities_removed) || [],
    profile: (v.changes && v.changes.profile_changed) || [], isCurrent: v.version === current,
  }))
}

/** Assignable roles for the assign dialog: active custom roles (an archived one cannot be newly assigned) and the template. */
export const assignableCustom = (roles) => (roles || []).filter(r => (r.status || 'active') === 'active')
