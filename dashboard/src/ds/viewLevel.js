// View levels in the UI (spec docs/superpowers/specs/2026-11-23-view-granularity-audit.md, D12). Pure data and helpers
// (node --test). Which levels a page offers and what a person may pick is the server's answer (GET /api/me/view-scopes,
// from the Rust matrix); nothing here decides access. The remembered choice is a convenience: the header is validated on
// every request, and a stale choice falls back to a level the person holds, with a visible note.
import { NAV_PAGES } from './navLayout.js'
import { orgNamed } from './orgTree.js'

export const LEVEL_KEY = 'cc_view_level'
export const LEVEL_NAMES = { org: 'Organization', department: 'Department', workspace: 'Workspace', user: 'Me' }
export const levelName = (level) => LEVEL_NAMES[level] || String(level || '')

// Remembered per page (a choice on Costs does not move Runs); best effort: no storage, nothing remembered.
function readAll(storage) {
  try {
    const raw = (storage || globalThis.localStorage).getItem(LEVEL_KEY)
    const all = raw ? JSON.parse(raw) : {}
    return all && typeof all === 'object' && !Array.isArray(all) ? all : {}
  } catch {
    return {}
  }
}

export const TREE_PAGE = '*'   // the scope tree sidebar's choice: the default every page starts from (ds/treeScope.js)

export function loadLevel(page, storage) {
  const all = readAll(storage)
  const own = all[page]
  const v = own && typeof own.level === 'string' ? own : all[TREE_PAGE]
  if (!v || typeof v.level !== 'string') return null
  return { level: v.level, department: typeof v.department === 'string' ? v.department : '', ...(v === own ? {} : { tree: true }) }
}

/** The scope tree picked a folder: every page starts at that level from now on (the per-page choices are replaced, never fought). */
export function setTreeLevel(level, department = '', storage) {
  try {
    const st = storage || globalThis.localStorage
    st.setItem(LEVEL_KEY, JSON.stringify({ [TREE_PAGE]: { level, department } }))
  } catch { /* no storage: the choice lasts for the page */ }
}

export function saveLevel(page, level, department = '', storage) {
  try {
    const st = storage || globalThis.localStorage
    st.setItem(LEVEL_KEY, JSON.stringify({ ...readAll(st), [page]: { level, department } }))
  } catch { /* no storage: the choice lasts for the page */ }
}

// Sign-out or a different user: the next sign-in starts at its own default, never at the last user's department.
export function forgetLevel(storage) {
  try { (storage || globalThis.localStorage).removeItem(LEVEL_KEY) } catch { /* nothing remembered */ }
}

/** Whether the switcher is drawn: the server offers more than one level on this page (a single user, a plain member and a
 *  page the server does not roll up show nothing, and every request is exactly what it was). */
export function offersSwitcher(options) {
  if (!options || options.ok !== true || options.collapsed === true || !Array.isArray(options.levels) || options.served !== true) return false
  // the personal level ("Me", S8) is a second choice only where the server offers it (a recorded person on a run page)
  const meToo = options.levels.includes('user') && !!options.user && options.user.offered === true
  return options.levels.filter(l => l !== 'user').length > 1 || (meToo && options.levels.length > 1)
}

/** The level to open a page at: the remembered one if the person still holds it, else the workspace they are in when it is
 *  one they may pick (today's view), else the server's default. `note` explains a fall-back from a stale choice. */
export function reconcile(options, remembered, currentWorkspace = '') {
  if (!offersSwitcher(options)) return { level: '', department: '', note: '' }
  const levels = options.levels
  const depts = (options.departments || []).map(d => d.id)
  const usable = (r) => r && levels.includes(r.level) && (r.level !== 'department' || !r.department || depts.includes(r.department))
  if (usable(remembered)) return { level: remembered.level, department: remembered.level === 'department' ? remembered.department : '', note: '' }
  const inOptions = (options.workspaces || []).some(w => w.id === currentWorkspace)
  const fallback = levels.includes('workspace') && inOptions ? 'workspace' : (options.default_level || levels[0])
  const note = remembered && remembered.level && !remembered.tree
    ? `You cannot view the ${levelName(remembered.level)} level here; showing ${levelName(fallback)}.` : ''
  return { level: fallback, department: '', note }
}

/** One line naming the level and how many workspaces it covers, for the page header and the figures under it (D5). */
export function rollupLabel(options, level, department = '', orgName = '') {
  const ws = (options && options.workspaces) || []
  const depts = (options && options.departments) || []
  const n = (k) => `${k} workspace${k === 1 ? '' : 's'}`
  if (level === 'org') return `${orgNamed(orgName) ? String(orgName).trim() : 'Organization'}: ${n(ws.length)}`
  if (level === 'department') {
    const picked = department ? depts.filter(d => d.id === department) : depts
    const count = new Set(picked.flatMap(d => d.workspaces || [])).size
    const names = picked.map(d => d.name).join(', ') || 'none'
    return `${picked.length > 1 ? 'Departments' : 'Department'}: ${names}, ${n(count)}`
  }
  if (level === 'workspace') return 'Workspace'
  return levelName(level)
}

/** The breadcrumb segments (Organization > Department > Workspace) limited to the levels the person holds. */
export function crumbs(options, level, orgName = '') {
  const held = (options && options.levels) || []
  return ['org', 'department', 'workspace', 'user'].filter(l => held.includes(l)).map(l => ({ level: l, label: l === 'org' && orgNamed(orgName) ? String(orgName).trim() : levelName(l), current: l === level }))
}

// The workspace-prefix-free path of a URL path ("/w/ws_x/runs" -> "/runs").
const stripWs = (p) => String(p || '/').replace(/^\/w\/[^/]+/, '') || '/'

/** Whether `pathname` is the page `page` (a NAV_PAGES key) or one of its tabs: the level header is sent only while the
 *  person is on the page that chose it, so another page's calls to the same routes never carry a stale level. */
export function onPage(page, pathname) {
  const bases = (NAV_PAGES[page] && NAV_PAGES[page].paths) || []
  const p = stripWs(pathname)
  return bases.some(b => (b === '/' ? p === '/' : p === b || p.startsWith(b + '/')))
}

/** The Control tower page of a level (the roll-up routes /api/monitor/org, /departments/{id}, /workspaces/{id}). */
export function monitorPage(level, id = '', local = false) {
  if (level === 'org') return local ? '/control-tower' : '/account/monitor'
  if (level === 'department' && id) return `/account/departments/${encodeURIComponent(id)}/monitor`
  if (level === 'workspace' && id) return `/w/${encodeURIComponent(id)}/monitor`
  return null
}

/** Where a person lands on the Control tower: null when they hold the level (and entity) of the page they are on, else the
 *  page of the widest level they do hold (an org admin: the organization; a department admin: their department; a workspace
 *  admin: their workspace). The server still decides what each page answers (403 `level_not_allowed`). */
export function monitorLanding(options, at) {
  if (!options || options.ok !== true || options.collapsed === true) return null
  const levels = options.levels || []
  const held = levels.includes(at.level) && (at.level === 'org'
    || (at.level === 'department' && (options.departments || []).some(d => d.id === at.id))
    || (at.level === 'workspace' && (options.workspaces || []).some(w => w.id === at.id)))
  if (held) return null
  const first = levels.find(l => l !== 'user')
  if (first === 'org') return monitorPage('org')
  if (first === 'department') return monitorPage('department', ((options.departments || [])[0] || {}).id)
  if (first === 'workspace') return monitorPage('workspace', ((options.workspaces || [])[0] || {}).id)
  return null
}

/** The page a click on a level segment opens: the organization; the (first or named) department; the first workspace of
 *  the department being looked at, else the first workspace held. */
export function monitorChoice(options, level, department = '') {
  if (level === 'org') return monitorPage('org')
  if (level === 'department') return monitorPage('department', department || ((options.departments || [])[0] || {}).id)
  const all = options.workspaces || []
  const ws = all.find(w => !department || w.department_id === department) || all[0]
  return ws ? monitorPage('workspace', ws.id) : null
}

/** The "Me" choice the server did not offer on a run page: one line saying why (S8: the runs here are not attributed to
 *  people), or '' when the personal level is offered or the page has none. The switcher draws it as a disabled choice. */
export function meUnavailable(options) {
  if (!options || options.ok !== true || !options.user || options.user.offered || options.user.why !== 'not_attributed') return ''
  return 'Runs here are not attributed to people, so there is no list of your own runs.'
}

/** What a "my runs" answer says when it has no rows: attribution that is not recorded at all, or a person with no run. */
export function myRunsEmpty(data) {
  if (!data || data.level !== 'user' || !data.attribution) return ''
  return data.attribution.recorded === 0
    ? 'Runs from this client are not attributed to people, so there is no list of your own runs.'
    : 'No runs of yours in this window.'
}

/** The line a leveled answer prints about itself (D5, measure 11): its level and how many workspaces it rolls up. '' for
 *  an answer with no level (the one-workspace read), so a page draws nothing there. `data` is the response body. */
export function stampText(data) {
  if (!data || !data.level || !Array.isArray(data.workspaces)) return ''
  const n = data.workspaces.length
  return `${levelName(data.level)} level: rolled up over ${n} workspace${n === 1 ? '' : 's'}`
}
