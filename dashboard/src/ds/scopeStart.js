// Where the scope tree starts (shared by the modern and the Classic sidebar so both open on the same folder and tab): the folder the URL names,
// else the last one visited, else the organization; the tab follows the page (an Admin console page opens the Admin tab). Pure, node --test.
import { parseWsPath } from '../shell.js'
import { get, selectNode, under } from './scopeTree.js'
import { currentPageKey, pagesForFolder } from './folderPages.js'
import { loadTreeScope, startFolder } from './treeScope.js'

export function startCtx(tree, base, pathname, groups, remembered = loadTreeScope(), area = '') {
  const wsNow = (parseWsPath(pathname) || {}).ws || ''
  const id = remembered && get(tree, remembered) && get(tree, remembered).canOpen && (!wsNow || under(tree, wsNow, remembered)) ? remembered : startFolder(tree, pathname, null)
  if (!id) return base
  const n = get(tree, id)
  const adminPage = currentPageKey(pagesForFolder(groups, 'admin', n.kind), pathname)
  // in the Admin area (the top Admin tab) the tree opens on its Admin tab even on a page with no row of its own (the organization tree), so
  // the workspace pages (Overview, Runs, ...) are never listed there, not even for the first draw
  const inAdmin = area === 'account' && pagesForFolder(groups, 'admin', n.kind).length > 0
  const tab = inAdmin ? 'admin' : area === 'workspace' ? 'ws' : adminPage && !currentPageKey(pagesForFolder(groups, 'ws', n.kind), pathname) ? 'admin' : 'ws'
  return selectNode(tree, { ...base, open: new Set([tree.rootId]) }, id, { tab })
}

/** The tab the tree shows: the Config (admin) pages in the Admin area when the folder has any, otherwise Workspace. */
export const sidebarTab = (area, adminHere) => (adminHere && area === 'account' ? 'admin' : 'ws')

/** The tabs of the tree's strip: one tab per area (Config in the Admin area, Workspace elsewhere); the link under it goes to the other area. */
export const sidebarTabs = (area, adminHere) => (adminHere && area === 'account' ? [['admin', 'Admin console']] : [['ws', 'Workspace']])
