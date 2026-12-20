// The Projects page (shared mode, per workspace): the projects the signed-in user may enter, a team project's members
// and bound catalogs, and who may change them. Shaping and rules only; the server decides (the guard checks workspace
// admin for every write, and personal projects are never editable).

export const KIND_WORDS = { team: 'Team project', personal: 'Personal project' }
export const NAME_MAX = 128
const PRINCIPAL = /^[A-Za-z0-9_.@-]{1,64}$/
const arr = x => (Array.isArray(x) ? x : [])

/** Rows of GET /api/w/{ws}/projects: team projects first, then personal, each by name. */
export function projectRows(d) {
  const list = Array.isArray(d) ? d : arr(d && d.projects)
  return list.filter(p => p && typeof p.id === 'string').map(p => ({
    id: p.id, name: String(p.name || p.id), kind: p.kind === 'personal' ? 'personal' : 'team',
    word: KIND_WORDS[p.kind] || KIND_WORDS.team,
  })).sort((a, b) => (a.kind === b.kind ? a.name.localeCompare(b.name) : a.kind === 'team' ? -1 : 1))
}

/** The detail of GET /api/w/{ws}/projects/{id}: members, catalogs, run count. null for anything else. */
export function projectDetail(d) {
  if (!d || typeof d !== 'object' || typeof d.id !== 'string') return null
  return {
    id: d.id, name: String(d.name || d.id), kind: d.kind === 'personal' ? 'personal' : 'team', owner: d.owner || '',
    members: arr(d.members).map(String), catalogs: arr(d.catalogs).map(String),
    runs: typeof d.runs === 'number' ? d.runs : null, archived: d.status === 'archived',
  }
}

/** Whether the user sees edit buttons: a workspace admin or an org admin, and only on a team project. */
export function canEdit({ myRole, orgRole } = {}, project) {
  return (myRole === 'admin' || orgRole === 'admin') && !!project && project.kind === 'team'
}

/** Whether the user may create a project: a workspace admin or an org admin. */
export function canCreate({ myRole, orgRole } = {}) {
  return myRole === 'admin' || orgRole === 'admin'
}

/** A fixed message for a bad project name, null when fine. */
export function nameError(v) {
  const t = String(v || '').trim()
  if (!t) return 'Enter a name'
  if (t.length > NAME_MAX) return `At most ${NAME_MAX} characters`
  return null
}

/** The body of POST /api/w/{ws}/projects. */
export function createBody(v) {
  return { name: String(v.name || '').trim(), members: arr(v.members), catalogs: arr(v.catalogs) }
}

/** Members a project can still add: workspace members (users and groups) not yet in it. */
export function memberChoices(wsMembers, project) {
  const have = new Set(project ? project.members : [])
  const seen = new Set()
  return arr(wsMembers).filter(m => m && PRINCIPAL.test(String(m.principal_id)) && !have.has(m.principal_id) && !seen.has(m.principal_id) && seen.add(m.principal_id))
    .map(m => ({ value: m.principal_id, label: `${m.display_name || m.principal_id}${m.kind === 'group' ? ' (group)' : ''}` }))
}

/** Catalogs bound to the workspace that the project does not use yet. */
export function catalogChoices(bindings, project) {
  const have = new Set(project ? project.catalogs : [])
  return arr(bindings).map(b => ({ value: b.catalog || b.catalog_id, label: b.name || b.catalog || b.catalog_id }))
    .filter(o => o.value && !have.has(o.value))
}

/** The server's fixed error codes in words. */
const ERRORS = {
  name_taken: 'A project with this name exists in this workspace.', unknown_principal: 'That member does not exist.',
  catalog_not_bound: 'That catalog is not bound to this workspace.', project_not_found: 'The project was not found, or you may not enter it.',
  personal_project: 'A personal project cannot be edited.', projects_need_shared_mode: 'Projects exist only in a shared install.',
}
export function errorWords(e) {
  const m = e && e.message ? String(e.message) : String(e || '')
  return ERRORS[m] || m || 'The server did not accept the change.'
}
