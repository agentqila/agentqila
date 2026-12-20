// 'Configuration by level': the order of levels, the settings of one level, the matrix of settings by level and the values
// that come from cc.config.json. Built on GET /api/config/overview items ({name, label, level, source, value, to}); the
// backend reports Instance, Account, Org and Namespace levels only, so Department, Workspace, Catalog and Agent are empty
// with a reason. The order follows the real hierarchy: the ownership tree (Organization > Department > Workspace) and the
// data tree (Organization > Catalog > Namespace) that a workspace is attached to through grants. 'Account' is the
// organization's console (org-admin settings such as workspace quotas and tool policy), so it sits beside Organization,
// never above it.
const arr = (x) => (Array.isArray(x) ? x : [])

export const CONFIG_LEVELS = [
  { id: 'Instance', label: 'Instance' },
  { id: 'Org', label: 'Organization' },
  { id: 'Account', label: 'Account', reason: 'Organization console settings (set by an organization admin).' },
  { id: 'Department', label: 'Department', reason: 'Departments own workspaces; the backend declares no settings at this level yet.' },
  { id: 'Workspace', label: 'Workspace', reason: 'Workspace settings live on each workspace Settings page; the backend declares none here yet.' },
  { id: 'Catalog', label: 'Catalog', reason: 'The backend declares no settings at the catalog level yet.' },
  { id: 'Namespace', label: 'Namespace' },
  { id: 'Agent', label: 'Agent', reason: 'The backend declares no settings at the agent level yet.' },
]
export const LEVEL_LABEL = Object.fromEntries(CONFIG_LEVELS.map((l) => [l.id, l.label]))
export const LEVEL_REASON = Object.fromEntries(CONFIG_LEVELS.map((l) => [l.id, l.reason || '']))
export const LEVEL_ORDER_TEXT = 'Order: Instance > Organization (and its Account console) > Department > Workspace > Catalog > Namespace > Agent. A workspace belongs to a department and reaches catalogs and namespaces through grants. A higher level sets a ceiling. Lower levels may only narrow it, never widen it. Labels say where each value comes from: inherited from a level, overridden here, or locked by a level.'

/** The label of where a value comes from, in the wireframe's words. */
export function sourceLabel(source) {
  const s = String(source || '')
  if (/^cc\.config\.json/.test(s)) return 'Locked by cc.config.json'
  if (/env var/.test(s)) return 'Set by environment variable'
  if (/^UI/.test(s)) return 'Set in the UI'
  if (s === 'default') return 'Default (not set)'
  return s || 'Unknown'
}

/** Items of a level. */
export function levelItems(items, level) {
  return arr(items).filter((i) => i && i.level === level)
}

/** Rows of the matrix: one per setting, the cell of its natural level marks where it is decided. Other levels are not
 * declared by the backend, so they read 'not declared' rather than a dash (which would claim they cannot be set). */
export function matrixRows(items) {
  return arr(items).filter((i) => i && i.label).map((i) => ({ name: i.label, cells: CONFIG_LEVELS.map((l) => (l.id === i.level ? 'Sets here' : 'not declared')) }))
}

/** Items whose value comes from cc.config.json (they lock the setting in the UI). */
export function fileItems(items) {
  return arr(items).filter((i) => i && /^cc\.config\.json/.test(String(i.source || '')))
}

/** Counts per level for the picker: how many settings the backend reports there. */
export function levelCounts(items) {
  return Object.fromEntries(CONFIG_LEVELS.map((l) => [l.id, levelItems(items, l.id).length]))
}
