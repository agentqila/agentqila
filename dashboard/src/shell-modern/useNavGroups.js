// The groups of pages (Observe, Evaluate, Govern, Context catalog, Admin) both shells draw from: the inputs the Classic shells would list
// (shell.js navFor / workspaceNavFor / accountNavFor), mapped by modernNav.js, narrowed by the capability policy and the role view. One
// pipeline for the modern frame and for the Classic scope tree sidebar, so the two cannot list different pages.
import { useMemo } from 'react'
import { useStore } from '../store'
import { rememberedWorkspace } from '../api'
import { accountNav, accountNavFor, areasFor, navFor, parseWsPath, workspaceNavFor } from '../shell'
import { navItemAllowed, useExcludedMap } from '../ds/capability'
import { applyViewToGroups, filterAccountSections } from '../ds/roleViews'
import { isWorkspaceAdmin } from '../ds/applicationsView'
import { allowGroups, buildModernNav } from './modernNav'

// The inputs the classic shells would draw their sidebar from, gathered once. `legacy`: Layout (local install without the workspace shell).
export function useNavInputs({ legacy, area, areas, nav, ctx, view }) {
  return useMemo(() => {
    const isAdmin = !!ctx && ctx.role === 'admin'
    if (legacy) {
      const as = areasFor(ctx)
      return { wsNav: nav || [], acctNav: null, accountTo: null, catalogTo: as.some(a => a.id === 'catalog') ? '/context-catalog' : null,
        adminNav: as.some(a => a.id === 'admin') ? navFor('admin', ctx, undefined, view) : [] }
    }
    const acctTab = (areas || []).find(a => a.id === 'account')
    const wsTab = (areas || []).find(a => a.id === 'workspace')
    let wsNav = nav || []
    if (area !== 'workspace') { const w = wsTab && parseWsPath(wsTab.to); wsNav = w ? workspaceNavFor(w.ws, ctx, view) : [] }
    let acctNav = null
    let accountTo = null
    if (area === 'account') acctNav = nav || []
    else if (acctTab) {
      acctNav = ctx && ctx.mode === 'local' ? accountNavFor(ctx, view) : (isAdmin ? filterAccountSections(accountNav, view) : null)
      if (!acctNav || !acctNav.length) { acctNav = null; accountTo = acctTab.to }
    }
    return { wsNav, acctNav, accountTo, catalogTo: null, adminNav: [] }
  }, [legacy, area, areas, nav, ctx, view])
}

/** {built, groups}: `built` is buildModernNav's answer (groups, unmapped, also); `groups` is what this person may open. `workspace`: the
 *  workspace the top bar names ({id}), when there is one. */
export function useNavGroups({ legacy = false, area = 'workspace', areas, nav, workspace }) {
  const ctx = useStore(s => s.catalogContext)
  const user = useStore(s => s.user)
  const workspaces = useStore(s => s.workspaces)
  const roleView = useStore(s => s.roleView)
  const excluded = useExcludedMap()
  const inputs = useNavInputs({ legacy, area, areas, nav, ctx, view: roleView })
  // who gets an Admin entry (scope-aware): needs the workspace you are in; a local install without the workspace shell keeps its rows (null)
  const wsTab = (areas || []).find(a => a.id === 'workspace')
  const wsIdNow = (workspace && workspace.id) || (wsTab && parseWsPath(wsTab.to) ? (rememberedWorkspace() || parseWsPath(wsTab.to).ws) : null)
  const wsAdmin = legacy ? null : isWorkspaceAdmin(user, workspaces, wsIdNow)
  const built = useMemo(() => buildModernNav({ ...inputs, wsAdmin, flags: { judges_rules: !!(ctx && ctx.judges_rules === true) } }), [inputs, wsAdmin, ctx])
  const groups = useMemo(() => applyViewToGroups(allowGroups(built.groups, i => navItemAllowed(i, excluded)), roleView), [built, excluded, roleView])
  return { built, groups }
}
