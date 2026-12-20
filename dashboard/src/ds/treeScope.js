// How a folder of the scope tree becomes the scope every page reads, without changing a URL scheme, a role-view key or an API route.
// The server already says what each node stands for (org-tree `links.view`: {level, department, workspace}); this file turns that
// into the three things the existing machinery takes:
//   * the VIEW LEVEL pages start at (ds/viewLevel.js setTreeLevel: the per-page switchers read it as their default and keep working),
//   * the WORKSPACE path (/w/<workspace>/...) for a workspace folder (shell.js switchTarget/wsPath: the page you are on stays the page),
//   * the remembered folder (cc.tree-scope) so the tree reopens where the person was.
import { parseWsPath, wsPath } from '../shell.js'

export const TREE_SCOPE_KEY = 'cc.tree-scope'

/** {level: org|department|workspace, department, workspace} of a tree node (the server's view context, else derived from its kind). */
export function scopeOfNode(node, tree) {
  if (!node) return { level: 'org', department: '', workspace: '' }
  const v = node.view
  if (v && typeof v.level === 'string') return { level: v.level, department: v.department || '', workspace: v.workspace || '' }
  if (node.kind === 'org') return { level: 'org', department: '', workspace: '' }
  if (node.kind === 'department') return { level: 'department', department: node.id, workspace: '' }
  const p = tree && node.parentId ? tree.byId[node.parentId] : null
  return { level: 'workspace', department: p && p.kind === 'department' ? p.id : '', workspace: node.id }
}

/** The URL to go to when a folder is chosen: the same page in the chosen workspace (the Overview from outside a workspace); null when
 *  nothing needs to move (organization and department folders change the level, not the page; a local install has no /w/ path). */
export function folderTarget(pathname, scope, { sharedPaths = true } = {}) {
  if (scope.level !== 'workspace' || !scope.workspace || !sharedPaths) return null
  const at = parseWsPath(pathname)
  if (at && at.ws === scope.workspace) return null
  const tail = at ? at.tail : '/'
  return wsPath(scope.workspace, tail.startsWith('/runs/') ? '/runs' : tail)
}

/** A page's href at the chosen folder: a workspace page is rebased onto the folder's workspace; everything else is unchanged. */
export function pageHref(to, scope) {
  const at = parseWsPath(to)
  return at && scope.level === 'workspace' && scope.workspace && at.ws !== scope.workspace ? wsPath(scope.workspace, at.tail) : to
}

export function loadTreeScope(storage) {
  try {
    const raw = (storage || globalThis.localStorage).getItem(TREE_SCOPE_KEY)
    const v = raw ? JSON.parse(raw) : null
    return v && typeof v.id === 'string' && v.id.length <= 200 ? v.id : null
  } catch { return null }
}
export function saveTreeScope(id, storage) {
  try { (storage || globalThis.localStorage).setItem(TREE_SCOPE_KEY, JSON.stringify({ id })) } catch { /* nothing remembered */ }
}

/** The folder the tree starts at: the one the person is in by URL (a /w/<ws>/ path), else the remembered one, else the organization. */
export function startFolder(tree, pathname, remembered) {
  const at = parseWsPath(pathname)
  if (at && tree.byId[at.ws] && tree.byId[at.ws].canOpen) return at.ws
  if (remembered && tree.byId[remembered] && tree.byId[remembered].canOpen) return remembered
  const root = tree.byId[tree.rootId]
  if (root && root.canOpen) return root.id
  // a person who may not open the organization: their first openable folder, shallowest first
  const open = Object.values(tree.byId).filter(n => n.canOpen).sort((a, b) => (a.kind === 'workspace') - (b.kind === 'workspace') || a.name.localeCompare(b.name))
  return open.length ? open[0].id : null
}
