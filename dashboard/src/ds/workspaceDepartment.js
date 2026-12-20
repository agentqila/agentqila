// Every workspace belongs to one department (the org's default, "General", unless another was chosen), so wherever a workspace
// is listed or created its department is named. Pure helpers; the data comes from GET /api/account/departments and the
// workspace rows' `department_id` / `department_name`.

/** "Workspace · Department", or just the workspace when the department is not known. */
export function workspaceWithDepartment(w) {
  const name = (w && (w.name || w.id)) || ''
  return w && w.department_name ? `${name} · ${w.department_name}` : name
}

/** Options for the create-workspace Department dropdown: active departments only, the default first, then by name. */
export function departmentOptionsFor(departments) {
  return (Array.isArray(departments) ? departments : [])
    .filter(d => d && d.status === 'active' && typeof d.id === 'string')
    .sort((a, b) => (b.is_default ? 1 : 0) - (a.is_default ? 1 : 0) || String(a.name).localeCompare(String(b.name)))
    .map(d => ({ value: d.id, label: d.is_default ? `${d.name} (default)` : d.name }))
}

/** The department the form starts on: the org default when it is active, else the first active one, else ''. */
export function defaultDepartmentId(departments) {
  const options = departmentOptionsFor(departments)
  const def = (Array.isArray(departments) ? departments : []).find(d => d && d.is_default && d.status === 'active')
  return def ? def.id : (options[0] ? options[0].value : '')
}
