// The level the Context catalog pages are looked at from. The server derives what each level shows (Rust cc-catalog scope_view:
// workspace = its bound catalogs, department = the union of its workspaces' bindings, organization = all) and answers the tree with a
// `scope` block; this file only chooses which level to ask for (header X-CC-Catalog-Scope) and words the scope line. Pure + a tiny store.
import { parseWsPath } from '../shell.js'

export const CATALOG_SCOPE_HEADER = 'X-CC-Catalog-Scope'
const KEY = 'cc.catalog-scope'

let override = ''
let info = null
const subs = new Set()
const emit = () => subs.forEach(f => f())

try { override = globalThis.sessionStorage.getItem(KEY) === 'org' ? 'org' : '' } catch { override = '' }

/** The value to send for a request, or '' (none): only catalog reads made from a Context catalog page carry it. An explicit "widen to the
 *  organization" wins; then a department folder chosen in the sidebar tree; then the workspace of the URL; else the organization. */
export function catalogScopeFor({ path, pathname, level = '', department = '', workspace = '', widened = false }) {
  if (!/^\/api\/catalog\/(tree|nodes|assets)(\/|\?|$)/.test(String(path || ''))) return ''
  if (!/(^|\/)context-catalog(\/|$)/.test(String(pathname || ''))) return ''
  if (widened) return 'org'
  if (level === 'department' && /^[A-Za-z0-9_-]{1,64}$/.test(department || '')) return `department:${department}`
  if (level === 'org') return 'org'   // the organization folder of the sidebar tree, chosen while on a workspace page
  const ws = (parseWsPath(pathname) || {}).ws || workspace
  if (ws && /^[A-Za-z0-9_-]{1,64}$/.test(ws)) return `workspace:${ws}`
  return 'org'
}

export const isWidened = () => override === 'org'
export function setWidened(v) {
  override = v ? 'org' : ''
  try { v ? globalThis.sessionStorage.setItem(KEY, 'org') : globalThis.sessionStorage.removeItem(KEY) } catch { /* the page keeps the choice until reload */ }
  emit()
}
export const getScopeInfo = () => info
export function setScopeInfo(v) { info = v && typeof v === 'object' ? v : null; emit() }
export const subscribe = (f) => { subs.add(f); return () => { subs.delete(f) } }

/** "Showing: Workspace Claude Code · Department General" (or Department X, or Organization). */
export function scopeLine(s) {
  if (!s) return ''
  if (s.level === 'workspace') return `Showing: Workspace ${s.name || s.id}${s.department && s.department.name ? ` · Department ${s.department.name}` : ''}`
  if (s.level === 'department') return `Showing: Department ${s.name || s.id}`
  return 'Showing: Organization'
}

/** The empty-state sentence for a level with no catalog. */
export function emptyWords(s) {
  if (!s || (s.counts && s.counts.catalogs > 0)) return ''
  if (s.level === 'workspace') return 'No catalogs are bound to this workspace yet.'
  if (s.level === 'department') return 'None of this department\'s workspaces has a catalog bound yet.'
  return ''
}

/** Where to bind a catalog for this level: a workspace's Catalogs settings tab; a department has no binding of its own (its workspaces do). */
export function bindTo(s) {
  return s && s.level === 'workspace' && s.id ? `/w/${s.id}/settings/catalogs` : '/account/workspaces'
}
