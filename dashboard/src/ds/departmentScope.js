// The department step of the workspace switcher (ownership tree: Organization > Department > Workspace). Built only from
// the department_id / department_name that GET /api/workspaces carries for each workspace (the stored mapping); a
// workspace without one is never given an invented department. Pure.
export const ALL_DEPARTMENTS = ''

/** The departments of the listed workspaces, by name, each with its workspace count; [] when none is known (local mode). */
export function departmentOptions(workspaces) {
  const by = new Map()
  for (const w of Array.isArray(workspaces) ? workspaces : []) {
    if (!w || !w.department_id) continue
    const d = by.get(w.department_id) || { id: w.department_id, name: w.department_name || w.department_id, count: 0 }
    d.count += 1
    by.set(w.department_id, d)
  }
  return [...by.values()].sort((a, b) => String(a.name).localeCompare(String(b.name)))
}

/** The workspaces under one department (all of them for ALL_DEPARTMENTS). */
export function workspacesIn(workspaces, departmentId) {
  const list = Array.isArray(workspaces) ? workspaces : []
  return departmentId ? list.filter(w => w && w.department_id === departmentId) : list
}

/** The department to preselect: the current workspace's, when it is known. */
export function departmentOf(workspaces, workspaceId) {
  const w = (Array.isArray(workspaces) ? workspaces : []).find(x => x && x.id === workspaceId)
  return (w && w.department_id) || ALL_DEPARTMENTS
}
