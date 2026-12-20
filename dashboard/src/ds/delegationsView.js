// Delegated administration (enterprise model D-E1): view models for the delegations panels and the shell. Pure functions:
// the server (Rust `cc_catalog::delegated`) decides who may appoint or see what; these only shape what it answered.

// Role options for a scope, from the core's `role_options` (never typed here). -> [{value, label, summary}]
export function roleOptionsFor(options, scopeKind) {
  return (Array.isArray(options) ? options : [])
    .filter(o => o && Array.isArray(o.scope_kinds) && o.scope_kinds.includes(scopeKind))
    .map(o => ({ value: o.role, label: o.label || o.role, summary: o.summary || '' }))
}

const ROLE_FALLBACK = { department_admin: 'Department admin', application_owner: 'Application owner', auditor: 'Auditor' }

// Rows for a panel: who, role label, scope, who appointed and when. `roles` are the core's role options.
export function delegationRows(delegations, roles = [], candidates = []) {
  const label = Object.fromEntries((roles || []).map(o => [o.role, o.label]))
  const names = Object.fromEntries((candidates || []).map(c => [c.id, c.name]))
  return (Array.isArray(delegations) ? delegations : [])
    .filter(d => d && !d.revoked_at)
    .map(d => ({
      id: d.delegation_id,
      who: names[d.principal_id] || d.principal_id,
      principal: d.principal_id,
      role: label[d.role] || ROLE_FALLBACK[d.role] || d.role,
      scope: d.scope_kind === 'org' ? 'Organization' : `${d.scope_kind} ${d.scope_id}`,
      appointedBy: d.created_by_role ? `${d.created_by} (${d.created_by_role.replace('_', ' ')})` : d.created_by,
      appointedAt: (d.created_at || '').slice(0, 10),
    }))
}

// Principals a new delegation may name: the candidates the server listed, less those who already hold `role` here.
export function principalChoices(candidates, delegations, role) {
  const held = new Set((delegations || []).filter(d => !d.revoked_at && d.role === role).map(d => d.principal_id))
  return (candidates || []).filter(c => c && c.id && !held.has(c.id)).map(c => ({ value: c.id, label: c.name || c.id }))
}

// Whether the caller holds any delegated administration (from /api/account/me/scopes).
export function hasDelegation(scopes) {
  if (!scopes) return false
  return (scopes.department_admin || []).length > 0 || !!scopes.auditor?.org || (scopes.auditor?.departments || []).length > 0
}

// Whether the caller administers anything in the hierarchy: a delegation (department admin, auditor) or a workspace they administer
// (`/api/account/me/scopes` carries `workspace_admin`). The pages whose server routes decide by scope (Organization tree,
// Compliance frameworks, Get started) are reachable for exactly these callers; the server still decides what each may do.
export function administers(scopes) {
  return hasDelegation(scopes) || (scopes?.workspace_admin || []).length > 0
}

// Where the Admin tab of a delegated caller opens: the Departments page when they hold a delegation, else the organization tree.
export function delegatedHome(scopes) {
  return hasDelegation(scopes) ? '/account/departments' : '/account/organization'
}

// Whether the caller is a department or workspace administrator (an auditor reads, so is not one).
export function administersScope(scopes) {
  return (scopes?.department_admin || []).length > 0 || (scopes?.workspace_admin || []).length > 0
}

// The pages a delegated administrator sees beyond Departments. Compliance frameworks and Get started: department and workspace
// admins (the server's scope rule; the Compliance picker lists only their scopes). Organization tree: everyone who administers or
// audits anything (the Rust org_tree filters it to their branch).
function delegatedPages(scopes) {
  return ['/account/organization', ...(administersScope(scopes) ? ['/account/compliance-frameworks', '/account/get-started'] : [])]
}

// The Account sidebar a delegated (non org admin) administrator sees: only the Departments page, plus (E2) one Monitor
// entry per department they administer (scopes.departments carries the names). Org admins keep the full navigation;
// anyone else sees none.
export function delegatedAccountNav(nav, scopes, isAdmin) {
  if (isAdmin) return nav
  if (!administers(scopes)) return []
  const auditor = !!scopes?.auditor?.org || (scopes?.auditor?.departments || []).length > 0
  const deleg = hasDelegation(scopes)
  const pages = delegatedPages(scopes)
  const kept = (nav || []).map(s => ({ ...s, items: s.items.filter(i => (deleg && i.to === '/account/departments') || (auditor && i.to === '/account/audit') || pages.includes(i.to)) }))
    .filter(s => s.items.length)
  const monitors = departmentMonitorLinks(scopes)
  return monitors.length ? [...kept, { section: 'Monitor', items: monitors }] : kept
}

// The department Monitor pages a department admin may open: one per administered department, named when known.
export function departmentMonitorLinks(scopes) {
  const names = Object.fromEntries((scopes?.departments || []).filter(d => d && d.id).map(d => [d.id, d.name || d.id]))
  return [...new Set(scopes?.department_admin || [])].filter(Boolean).map(id => ({
    to: departmentMonitorPath(id), label: `${names[id] || id} monitor`, icon: 'MO',
  }))
}

export function departmentMonitorPath(id) {
  return `/account/departments/${encodeURIComponent(id)}/monitor`
}

// The tabs of the delegated Departments page: Administrators always, Monitor when the caller administers a department.
export const DEPARTMENT_TABS = [{ id: 'admins', label: 'Administrators' }, { id: 'monitor', label: 'Monitor' }]
export function departmentTabs(scopes) {
  return (scopes?.department_admin || []).length ? DEPARTMENT_TABS : DEPARTMENT_TABS.slice(0, 1)
}
export function pickDepartmentTab(tabs, wanted) {
  return (tabs || []).some(t => t.id === wanted) ? wanted : 'admins'
}

// The departments a delegated page shows: an org admin's list as is; a department admin only its own.
export function visibleDepartments(departments, scopes, isAdmin) {
  if (isAdmin) return departments || []
  const mine = new Set(scopes?.department_admin || [])
  return (departments || []).filter(d => mine.has(d.id))
}
