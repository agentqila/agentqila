// Pure model of the custom-roles screen (access plan, phase C): the role builder, the list with assignment counts, the
// assign dialog and the assignments table. The server (Rust: cc_catalog::custom_roles) decides every rule: which actions
// a role may hold, which level they work at, names, deletion. It sends each action with `eligible` and a `reason`; this
// module only groups and labels what it sent, and turns a server refusal into a sentence. A fixed-set field is a
// dropdown or a checkbox, never typed text.

export const LEVELS = ['org', 'department', 'workspace', 'namespace']
export const LEVEL_LABEL = { org: 'Organization', department: 'Department', workspace: 'Workspace', namespace: 'Namespace' }
export const LEVEL_HELP = {
  org: 'Assigned on the organization: applies everywhere',
  department: 'Assigned on one department: applies to its workspaces',
  workspace: 'Assigned on one workspace',
  namespace: 'Assigned on one namespace (or a catalog above it): applies to what is under it',
}
export const NAMESPACE_ADMIN = 'namespace_admin'

const REASONS = {
  content_action: 'Stored content is never part of a custom role',
  unknown_action: 'Not an action of this server',
  not_a_privilege: 'Not something a role can hold',
  escalation: 'Appointing or removing roles is not available to a custom role',
  engine_only: 'Decided by the registry approval rules, not by a role',
  role_only: 'Held by its own dedicated role only',
  above_level: 'Works above the level chosen for this role',
}
const REFUSALS = {
  ...REASONS,
  invalid_name: 'The name is 3-64 characters: letters, digits, spaces, - or _, starting with a letter or digit',
  reserved_name: 'That name belongs to a built-in role',
  name_taken: 'Another custom role already has that name',
  invalid_level: 'Choose a level',
  empty_actions: 'Choose at least one action',
  too_many_actions: 'Too many actions in one role',
  description_too_long: 'The description is too long (500 characters at most)',
  builtin_immutable: 'Built-in roles cannot be changed or deleted',
  builtin_not_assignable: 'Only the Namespace admin template can be assigned here',
  role_in_use: 'This role is still assigned: remove its assignments first',
  level_locked: 'The level cannot change while the role is assigned',
  level_mismatch: 'This role goes on a node of its own level',
  principal_kind: 'Assign to a person or a group',
  unknown_role: 'That role no longer exists',
  unknown_principal: 'That person or group does not exist',
  unknown_node: 'That node does not exist',
  already_assigned: 'This assignment already exists',
  audit_unavailable: 'The audit log could not be written, so nothing was changed',
}

/** A sentence for a server refusal (its `reason` or `error` code), naming the action when it sent one. */
export function refusalText(code, action) {
  const t = REFUSALS[code] || String(code || 'The change failed')
  return action ? `${t}: ${action}` : t
}

/** The reason an action is off in the builder (the server's code for it), or ''. */
export const reasonText = code => (code ? (REASONS[code] || String(code)) : '')

/** An empty builder draft, or one made from a stored role. */
export function emptyDraft(role) {
  return role
    ? { id: role.id, name: role.name, description: role.description || '', level: role.level, actions: [...(role.actions || [])] }
    : { id: '', name: '', description: '', level: 'org', actions: [] }
}

/** The request body of a draft. */
export const roleBody = d => ({ name: d.name.trim(), description: d.description.trim(), level: d.level, actions: [...d.actions] })

/** Why the draft cannot be saved yet (what the page can say before asking the server), or ''. */
export function draftProblem(d) {
  if (!d.name.trim()) return 'Give the role a name'
  if (!d.actions.length) return 'Choose at least one action'
  return ''
}

// Which actions fit a level (display only: the server checks it again on save). Mirrors cc_catalog::custom_roles::fits.
const FITS = { org: ['org', 'department', 'workspace', 'namespace'], department: ['department', 'workspace'], workspace: ['workspace'], namespace: ['namespace'] }

/**
 * The actions the builder offers for `level`, grouped by the level they work at: `[{level, label, rows: [{id, summary,
 * checked, disabled, reason}]}]`. An action the server marked not eligible is shown disabled with its reason (content
 * included); one above the chosen level is disabled too.
 */
export function actionGroups(actions, level, selected) {
  const chosen = new Set(selected || [])
  const fits = FITS[level] || []
  const groups = LEVELS.map(l => ({ level: l, label: LEVEL_LABEL[l], rows: [] }))
  for (const a of actions || []) {
    const g = groups.find(x => x.level === (a.level || 'org')) || groups[0]
    const above = !fits.includes(a.level || 'org')
    const reason = a.eligible === false ? reasonText(a.reason) : above ? REASONS.above_level : ''
    g.rows.push({ id: a.id, summary: a.summary || '', checked: chosen.has(a.id), disabled: !!reason, reason })
  }
  return groups.filter(g => g.rows.length)
}

/** Toggle one action in a draft. */
export function toggleAction(d, id, on) {
  const has = d.actions.includes(id)
  if (on && !has) return { ...d, actions: [...d.actions, id] }
  if (!on && has) return { ...d, actions: d.actions.filter(x => x !== id) }
  return d
}

/** A level change drops the chosen actions that no longer fit (the rest stay). */
export function setLevel(d, level, actions) {
  const fits = FITS[level] || []
  const levelOf = Object.fromEntries((actions || []).map(a => [a.id, a.level || 'org']))
  return { ...d, level, actions: d.actions.filter(id => fits.includes(levelOf[id] || 'org')) }
}

/** The list rows: `[{id, name, level, levelLabel, actions, assignments, assignedText, canDelete, deleteReason}]`. */
export function roleRows(roles) {
  return (roles || []).map(r => {
    const n = Number(r.assignments || 0)
    return {
      id: r.id, name: r.name, description: r.description || '', level: r.level, levelLabel: LEVEL_LABEL[r.level] || r.level,
      actions: r.actions || [], assignments: n,
      assignedText: n === 0 ? 'Not assigned' : n === 1 ? 'Assigned once' : `Assigned ${n} times`,
      canDelete: n === 0, deleteReason: n === 0 ? '' : REFUSALS.role_in_use,
    }
  })
}

/** The built-in rows (the Namespace admin template is the only assignable one). */
export function builtinRows(builtin) {
  return (builtin || []).map(b => ({ id: b.id, name: b.name, level: b.level, levelLabel: LEVEL_LABEL[b.level] || b.level,
    summary: b.summary || '', assignable: !!b.assignable, template: b.id === NAMESPACE_ADMIN }))
}

/** The roles the assign dialog's dropdown offers: custom roles plus the Namespace admin template, `[{value, label, level}]`. */
export function assignableRoles(roles, builtin) {
  const own = (roles || []).map(r => ({ value: r.id, label: `${r.name} (${LEVEL_LABEL[r.level] || r.level})`, level: r.level }))
  const tmpl = (builtin || []).filter(b => b.assignable).map(b => ({ value: b.id, label: `${b.name} (template)`, level: b.level }))
  return [...own, ...tmpl]
}

/**
 * The node dropdown for a level: `[{value, label}]`. org: the organization; department, workspace: their lists;
 * namespace: the catalog tree's namespaces.
 */
export function nodeOptions(level, { org, departments, workspaces, nodes } = {}) {
  if (level === 'org') return [{ value: (org && org.id) || 'org_default', label: (org && org.name) || 'Organization' }]
  if (level === 'department') return (departments || []).map(d => ({ value: d.id ?? d.department_id, label: d.name }))
  if (level === 'workspace') return (workspaces || []).map(w => ({ value: w.id, label: w.name }))
  if (level === 'namespace') return (nodes || []).filter(n => n.kind === 'namespace').map(n => ({ value: n.id, label: n.name }))
  return []
}

/** The request body of the assign form (the node kind is the role's level). */
export const assignBody = f => ({ role_id: f.role, principal_id: f.principal, node_kind: f.level, node_id: f.node })

/** Why the assign form cannot be sent yet, or ''. */
export function assignProblem(f) {
  if (!f.role) return 'Choose a role'
  if (!f.principal) return 'Choose a person or group'
  if (!f.node) return 'Choose where it applies'
  return ''
}

/** The assignments table rows: who, what role, where, by whom. */
export function assignmentRows(rows) {
  return (rows || []).map(a => ({
    id: a.id, role: a.role_name || a.role_id, roleId: a.role_id, who: a.principal_name || a.principal_id,
    whoKind: a.principal_kind === 'group' ? 'Group' : 'Person',
    where: `${LEVEL_LABEL[a.node_kind] || a.node_kind}: ${a.node_name || a.node_id}`,
    by: a.assigned_by || '', at: a.assigned_at ? String(a.assigned_at).slice(0, 10) : '',
  }))
}
