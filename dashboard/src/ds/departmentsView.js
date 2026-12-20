// Pure helpers of Account > Departments (node --test covers them): the list filter and rows, the name check of the
// create form, and which workspaces can be moved into a department.

export const NAME_MAX = 128

export const DEPARTMENTS_INTRO = 'A department groups workspaces and sets who administers and budgets them. It does not grant anyone access to the workspaces inside it: workspace membership and explicit grants do that.'

// Inline check of a new (or renamed) department name against the others. Returns an error sentence or ''.
export function nameProblem(name, departments, exceptId) {
  const v = String(name || '').trim()
  if (!v) return 'Give the department a name.'
  if (v.length > NAME_MAX) return `Use at most ${NAME_MAX} characters.`
  const taken = (departments || []).some(d => d.id !== exceptId && String(d.name).trim().toLowerCase() === v.toLowerCase())
  return taken ? 'A department with this name already exists.' : ''
}

export function lengthHint(name) { return `${String(name || '').length}/${NAME_MAX}` }

// Rows of the left list: default first, then by name; `admins` maps a department id to its appointed count.
export function departmentRows(departments, admins, query) {
  const q = String(query || '').trim().toLowerCase()
  return (departments || [])
    .filter(d => !q || String(d.name).toLowerCase().includes(q))
    .map(d => ({ id: d.id, name: d.name, workspaces: d.workspaces ?? 0, admins: (admins || {})[d.id] ?? null, isDefault: !!d.is_default, status: d.status }))
    .sort((a, b) => Number(b.isDefault) - Number(a.isDefault) || String(a.name).localeCompare(String(b.name)))
}

// True when the only active department is the built-in one (the empty state then offers the first real department).
export function onlyDefault(departments) {
  const active = (departments || []).filter(d => d.status === 'active')
  return active.length > 0 && active.every(d => d.is_default)
}

export function count(n, one, many = `${one}s`) { return `${n} ${n === 1 ? one : many}` }

// Workspaces that can move into `departmentId` (owned elsewhere), and those already in it.
export function movableWorkspaces(workspaces, departmentId) {
  return (workspaces || []).filter(w => w.department_id !== departmentId)
}
export function workspacesIn(workspaces, departmentId) {
  return (workspaces || []).filter(w => w.department_id === departmentId)
}

// The danger zone: the default department is never renamed or archived; one holding workspaces cannot be archived.
export function lifecycleState(department, workspaceCount) {
  if (!department) return { rename: false, archive: false, why: '' }
  if (department.is_default) return { rename: false, archive: false, why: 'The default department always stays: it cannot be renamed or archived.' }
  if (department.status === 'active' && workspaceCount > 0) return { rename: true, archive: false, why: 'Move every workspace out of this department before archiving it.' }
  return { rename: true, archive: true, why: '' }
}
