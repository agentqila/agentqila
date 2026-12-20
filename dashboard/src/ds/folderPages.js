// The pages that live INSIDE the selected folder (spec 2026-11-25-scope-tree-sidebar.md, behaviours 1 to 3). Pure, node --test.
// The groups and pages come from the modern nav (shell-modern/modernNav.js: Observe, Evaluate, Govern, Context catalog, Admin), already
// narrowed to what this person may open; this file only decides which of them show at which folder level, how they fold ("only the
// current group, and in it only the current page"), and which are hidden or reordered by the person. No URL, key or route changes.
import { ADMIN_PAGES } from './adminLayout.js'
import { byOrder, groupKey, pageKey } from './scopePrefsOps.js'

// Pages that exist only for one workspace (the view-level model: Rust view_scopes). Everything else is offered at every level.
export const WORKSPACE_ONLY = new Set(['control-tower', 'debug'])
// Pages whose figures SUM the folder at the department and organization level (a sigma on the row).
export const SUMS = new Set(['overview', 'runs', 'incidents', 'quality', 'guard', 'cost', 'audit'])
// The Admin tab: which levels a console page is offered at, by its scope in ds/adminLayout.js ADMIN_PAGES.
const ADMIN_LEVELS = { organization: 'o', instance: 'o', department: 'od', workspace: 'odw', personal: 'odw' }

const base = (to) => String(to || '').split(/[?#]/)[0].replace(/(.)\/+$/, '$1')
const ADMIN_SCOPE_BY_PATH = (() => {
  const m = new Map()
  for (const p of Object.values(ADMIN_PAGES)) for (const mode of ['shared', 'local', 'plain']) if (p[mode] && !m.has(p[mode])) m.set(p[mode], p.scope)
  return m
})()

/** The levels ('o', 'd', 'w') a console page is offered at, by its URL; unknown pages are organization-level. */
export const adminLevelsOf = (to) => ADMIN_LEVELS[ADMIN_SCOPE_BY_PATH.get(base(to))] || 'o'

export const settingsName = (kind) => (kind === 'org' ? 'Setup' : kind === 'department' ? 'Department settings' : 'Workspace settings')

/** The Workspace tab's groups at a folder level: the Observe, Evaluate, Govern, Context catalog pages that exist at that level. */
export function workspaceGroups(groups, level) {
  return (groups || []).filter(g => g.id !== 'admin').map(g => ({
    id: g.id, label: g.label,
    items: g.items.filter(i => level === 'w' || !WORKSPACE_ONLY.has(i.key)).map(i => ({ key: i.key, label: i.label, to: i.to, toWhenOff: i.toWhenOff, icon: i.icon, disabled: !!i.disabled, title: i.title, sum: level !== 'w' && SUMS.has(i.key), item: i })),
  })).filter(g => g.items.length)
}

/** The Admin tab's groups: the console's own groups (People and access, Organization, ...) filtered to the folder level, and the
 *  Settings page of a workspace. Each console group keeps its name, so the Admin groups stay the 3 to 7 the layout defines. */
export function adminGroups(groups, level, kindWord) {
  const admin = (groups || []).find(g => g.id === 'admin')
  if (!admin) return []
  const out = []
  const settings = admin.items.find(i => i.key === 'settings')
  const acct = admin.items.find(i => i.key === 'account')
  // the workspace's own settings page: the Admin entry's row (a workspace admin without the console), or, for an organization admin, the
  // "Workspace settings" tab the console's Workspaces row carries (so it is a visible row at a workspace folder, not only a right-click)
  const wsSettings = settings ? { to: settings.to, icon: settings.icon }
    : (acct ? (acct.kids || []).flatMap(k => k.tabs || []).filter(t => t.label === 'Workspace settings').map(t => ({ to: t.to, icon: acct.icon }))[0] : null)
  if (wsSettings && level === 'w') out.push({ id: 'settings', label: 'Settings', items: [{ key: 'settings', label: settingsName('workspace'), to: wsSettings.to, icon: wsSettings.icon, sum: false }] })
  if (acct) {
    const runs = []
    for (const k of acct.kids) {
      if (!adminLevelsOf(k.to).includes(level)) continue
      if (k.to === '/account/get-started' && level !== 'o') continue   // instance-wide: shown at the organization folder only
      const g = k.group || 'Console'
      let run = runs.find(r => r.label === g)
      if (!run) { run = { id: `console:${g}`, label: g, items: [] }; runs.push(run) }
      run.items.push({ key: `console:${k.to}`, label: level !== 'w' && k.to === '/account/settings' ? settingsName(kindWord) : k.label, to: k.to, icon: acct.icon, sum: false, item: k })
    }
    out.push(...runs.filter(r => r.items.length))
    if (!acct.kids.length && acct.to && level === 'o') out.push({ id: 'console', label: 'Admin console', items: [{ key: 'console', label: acct.label, to: acct.to, icon: acct.icon, sum: false }] })
  }
  return out
}

/** The groups of one folder for the active tab. `kind` is the folder's kind (org, department, workspace). */
export function pagesForFolder(groups, tab, kind) {
  const level = kind === 'org' ? 'o' : kind === 'department' ? 'd' : 'w'
  return tab === 'admin' ? adminGroups(groups, level, kind) : workspaceGroups(groups, level)
}

/** Who gets the Admin tab: a person who holds something to administer. With `kind` (the folder's kind): only when the Admin tab has rows at that folder. */
export const hasAdminTab = (groups, kind) => {
  if (!(groups || []).some(g => g.id === 'admin' && g.items.length > 0)) return false
  if (!kind) return true
  // at a given folder (kind org | department | workspace) the tab shows only when the person has Admin rows there
  const level = kind === 'org' ? 'o' : kind === 'department' ? 'd' : 'w'
  return adminGroups(groups, level, kind).length > 0
}

/** The key of the current page among a folder's groups, from its URL (exact first, then the longest prefix). */
export function currentPageKey(pagesGroups, pathname) {
  const p = base(pathname)
  let best = null
  for (const g of pagesGroups) for (const i of g.items) {
    const t = base(i.to)
    if (!t) continue
    const exact = t === p
    const pre = p.startsWith(`${t}/`) && !/^\/w\/[^/]+$/.test(t) && t !== '/'
    if (exact) return i.key
    if (pre && (!best || t.length > best.len)) best = { key: i.key, len: t.length }
  }
  return best ? best.key : ''
}

/**
 * The group rows of a folder. Compact by default: only the group of the current page is listed, and inside it only the current page;
 * a "Show N more groups" row reveals the rest; opening a group header (its key `<folder>|<group>` in ctx.open) lists all its pages.
 * Hidden groups and pages leave the list (they show dimmed while ctx.showHidden). Returns {rows, more: {count, expanded} | null}.
 */
export function groupRowsOf(node, groups, ctx) {
  const tab = ctx.tab
  const isHid = (k) => ctx.hidden.has(k)
  const showHid = ctx.showHidden
  const vis = []
  for (const g of groups) {
    const gh = isHid(groupKey(tab, g.id))
    if (gh && !showHid) continue
    const items = g.items.filter(i => showHid || !isHid(pageKey(tab, i.key)))
    if (items.length) vis.push({ g, gh, items })
  }
  const holder = vis.find(v => v.items.some(i => i.key === ctx.page)) || vis[0]
  const all = ctx.open.has(`${node.id}|groups`)
  const rows = []
  let folded = 0
  for (const v of vis) {
    if (!all && v !== holder) { folded += 1; continue }
    const key = `${node.id}|${v.g.id}`
    const open = ctx.open.has(key)
    const ordered = byOrder(v.items, ctx.pageOrder[groupKey(tab, v.g.id)], i => i.key)
    const listed = open ? ordered : v.items.filter(i => i.key === ctx.page)
    rows.push({
      type: 'group', key, nodeId: node.id, groupId: v.g.id, label: v.g.label, open, hidden: v.gh, holds: v === holder, hiddenKey: groupKey(tab, v.g.id),
      all: ordered.map(i => ({ key: i.key, label: i.label, to: i.to, sum: i.sum, disabled: i.disabled })),
      items: listed.map(i => ({ type: 'page', key: `${key}|${i.key}`, pageId: i.key, groupId: v.g.id, nodeId: node.id, label: i.label, to: i.to, toWhenOff: i.toWhenOff, icon: i.icon, sum: i.sum, disabled: i.disabled, title: i.title,
        current: i.key === ctx.page, hidden: v.gh || isHid(pageKey(tab, i.key)), hiddenKey: pageKey(tab, i.key), viaGroup: v.gh })),
    })
  }
  const more = vis.length > 1 && (folded > 0 || all) ? { count: folded, expanded: all } : null
  return { rows, more }
}
