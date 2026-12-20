// The modern sidebar's structure (Observe / Evaluate / Govern / Context catalog / Admin) as a MAPPING over the classic navigation.
// It never decides who sees what: an entry exists only when the classic shell would list its page for this principal and mode
// (the sections come from shell.js workspaceNavFor / navFor / accountNavFor, which already apply local vs shared, admin, orgWide
// and the capability policy is applied by the caller with navItemAllowed). Sub-pages are existing routes of the same page, so
// every item maps to a real route; a page the app does not have yet is simply not listed.
import { PAGE_NAMES, parseWsPath, wsPath } from '../shell.js'
import { NAV_GROUPS, NAV_PAGES, MENUS, WORKSPACE_SECTION, WORKSPACE_SETUP, adminEntryFor } from '../ds/navLayout.js'

const tab = (path, label, flag) => ({ path, label: label || PAGE_NAMES[path] || path, ...(flag ? { flag } : {}) })

// Per page: icon and `tabs` (existing routes of the SAME page: views of one object). Tabs are never drawn as sidebar rows (one row per page; the page
// shows its own tab strip); they stay in the data for the palette and for the current-page match. Real sub-pages (the Connect menu, Compare runs,
// the Admin console's pages) are `kids`, built below. The group each page sits in and its label come from ds/navLayout.js, the
// same source the Classic sidebars read, so the two shells cannot drift. path: the classic page this entry stands for (workspace
// prefix removed); `paths` the alternatives of one page (the roll-up is /control-tower locally and /monitor in a workspace).
const ROWS = {
  overview: { icon: 'home' },
  connect: { icon: 'plug' },
  'control-tower': { icon: 'tower' },
  runs: { icon: 'play', tabs: [tab('/runs/heatmap'), tab('/runs/topology'), tab('/runs/lineage'), tab('/runs/traces'), tab('/runs/compare'), tab('/runs/explore')] },
  incidents: { icon: 'alert', tabs: [tab('/incidents/feed'), tab('/incidents/agent')] },
  debug: { icon: 'bolt', tabs: [tab('/debug/step')] },   // its Setup tab (/debug/setup) is also the Admin console's Debug setup row, so it is not drawn as a tab of the row here
  quality: { icon: 'star', tabs: [tab('/quality/dashboard'), tab('/quality/results'), tab('/quality/checks'), tab('/quality/reliability'),
    // behind the judges_rules flag (buildModernNav flags): Judges, Rules, Collections and the execution log
    tab('/quality/judges', 'Judges', 'judges_rules'), tab('/quality/rules', 'Rules', 'judges_rules'), tab('/quality/collections', 'Collections', 'judges_rules'), tab('/quality/judge-log', 'Judge log', 'judges_rules')] },
  // Offline evaluation: its own page, next to Quality (the tabs that were Quality's 'Evaluate (offline)' group; /quality/<tab> redirects here)
  'offline-eval': { icon: 'flask', tabs: [tab('/offline-eval/overview', 'Evaluation'), tab('/offline-eval/probes'), tab('/offline-eval/datasets'), tab('/offline-eval/review'), tab('/offline-eval/setups'), tab('/offline-eval/runs')] },
  compare: { icon: 'check' },
  guard: { icon: 'shield', tabs: [tab('/guard/approvals'), tab('/guard/security'), tab('/guard/alerts'), tab('/guard/tools'), tab('/guard/attachments')] },
  cost: { icon: 'coin', tabs: [tab('/cost/savings'), tab('/cost/limits'), tab('/cost/agents'), tab('/cost/models'), tab('/cost/combined')] },
  // Audit is its own row in both shells now; it is listed only where Settings is (it lives under /settings).
  audit: { icon: 'scroll', requires: '/settings', tabs: [tab('/settings/audit/changes'), tab('/settings/audit/compliance'), tab('/settings/audit/admin')] },
  coverage: { icon: 'gauge' },
  // Context catalog > Browse, with Tools next to it as a tab (tools are an asset kind; Tools is a workspace page, so its tab is drawn only in a workspace
  // shell, `wsOnly`). Later slices add the tabs of this area here (Dependencies, Classification) as real routes; no placeholder tabs.
  explore: { icon: 'db', tabs: [{ ...tab('/tools', 'Tools'), wsOnly: true, navKey: 'tools' }, { ...tab('/prompts', 'Prompts'), navKey: 'explore' }] },
  tools: { icon: 'layers' },
  settings: { icon: 'sliders' },
  account: { icon: 'building' },      // the ONE Admin console: filled from the sections the classic shell would offer (Account sections, or the R1 admin sections of a plain install)
}

export const STRUCTURE = NAV_GROUPS.map(g => ({
  id: g.id, label: g.label,
  items: g.pages.map(key => ({ key, label: NAV_PAGES[key].label, icon: ROWS[key].icon, path: NAV_PAGES[key].paths[0] || null, paths: NAV_PAGES[key].paths, tabs: ROWS[key].tabs || [], requires: ROWS[key].requires })),
}))

/** The classic page path of an href: the /w/<ws> prefix removed, the Overview is '/'. */
export function canon(to) {
  const w = parseWsPath(to)
  return w ? w.tail : (typeof to === 'string' ? to.replace(/(.)\/+$/, '$1') : to)
}

const flat = (sections) => (sections || []).flatMap(s => (s.items || []).filter(i => !i.hidden))

// Menus (ds/navLayout.js MENUS): Runs gets Compare runs next to its tabs. Only the children the role view leaves are shown. A hidden Runs:
// Compare stays a row.
function mergeMenus(items) {
  const sub = (key) => items.filter(c => MENUS[key].includes(c.key) && !c.disabled)
  const parentOf = (key) => (Object.keys(MENUS).find(m => MENUS[m].includes(key) && items.some(i => i.key === m)) || null)
  const mk = (c) => ({ key: c.key, label: c.label, to: c.to, ...(c.toWhenOff ? { toWhenOff: c.toWhenOff } : {}), ...(c.debugHeld ? { debugHeld: true } : {}), ...(c.disabled ? { disabled: true } : {}) })
  const out = []
  for (const i of items) {
    const parent = parentOf(i.key)
    if (parent && !i.disabled) continue
    if (i.key === 'runs') out.push({ ...i, kids: sub('runs').map(mk) })
    else out.push(i)
  }
  return out
}

// The Admin area (scope-aware). `entry` = adminEntryFor(): 'legacy' (no workspace shell: the rows stay as the classic shell lists them),
// 'console' (organization admin), 'workspace' (workspace admin) or 'none' (member, viewer).
// Workspace section: the settings row of the workspace you are in becomes the first submenu (General, Members, ...) of the Admin entry; a workspace
// admin without the console gets an "Admin" entry holding only that section. The Control tower (workspace roll-up) is an Observe row.
// ONE row for the whole set: "Workspace settings" opens the settings page, whose own tab strip (General, Members, Catalogs, Tokens, Evaluation) is the
// way to the rest. The tabs are data (`tabs`) for the palette and the current-page match, never sidebar rows.
const wsSettingsTabs = (settingsTo) => WORKSPACE_SECTION.pages.map(p => ({
  label: p.label, to: p.tab ? (parseWsPath(settingsTo) ? wsPath(parseWsPath(settingsTo).ws, `/settings/${p.tab}`) : `${settingsTo.replace(/\/+$/, '')}/${p.tab}`) : settingsTo,
})).filter(t => t.to !== settingsTo)
const wsSettingsKid = (settingsTo) => ({ key: 'settings', label: NAV_PAGES.settings.label, to: settingsTo, scope: 'workspace', tabs: wsSettingsTabs(settingsTo) })

// The workspace configuration tabs (Clients, Applications, Agents, Projects: ds/navLayout.js WORKSPACE_SETUP) at the workspace of `settingsTo`.
const setupTabs = (settingsTo) => WORKSPACE_SETUP.map(p => ({ label: p.label, to: parseWsPath(settingsTo) ? wsPath(parseWsPath(settingsTo).ws, NAV_PAGES[p.key].paths[0]) : NAV_PAGES[p.key].paths[0], navKey: p.key }))

function adminArea(groups, entry, also) {
  let adm = groups.find(g => g.id === 'admin')
  const take = (key) => { const i = adm ? adm.items.findIndex(x => x.key === key) : -1; return i < 0 ? null : adm.items.splice(i, 1)[0] }
  if (entry !== 'legacy') {
    const settings = take('settings')
    if (settings && entry === 'none') {
      also.push({ label: 'Admin / Workspace settings', to: settings.to, icon: settings.icon })
      for (const t of setupTabs(settings.to)) also.push({ label: `Admin / Workspaces / ${t.label}`, to: t.to, icon: settings.icon })   // no sidebar row for a member: the palette still finds them
    }
    let host = adm && adm.items.find(i => i.key === 'account')
    if (settings && entry !== 'none') {
      const wsKid = host && host.kids.find(k => k.to === '/account/workspaces')
      // Workspace settings is a TAB of the console's Workspaces row (never a row of its own)
      // The Workspaces row already carries Clients, Applications, Agents and Projects (the Admin sections' tabs): they point at the workspace you are in
      if (wsKid) wsKid.tabs = [...(wsKid.tabs || []).map(t => (t.navKey && !parseWsPath(t.to) ? { ...t, to: setupTabs(settings.to).find(x => x.navKey === t.navKey).to } : t)), { label: NAV_PAGES.settings.label, to: settings.to }, ...wsSettingsTabs(settings.to)]
      else if (host) host.kids = [wsSettingsKid(settings.to), ...host.kids]
      else {
        host = { key: 'settings', label: NAV_PAGES.settings.label, icon: settings.icon, to: settings.to, kids: [], tabs: [...wsSettingsTabs(settings.to), ...setupTabs(settings.to)], title: 'Settings of this workspace' }
        if (!adm) { adm = { id: 'admin', label: 'Admin', items: [] }; groups.push(adm) }
        adm.items.unshift(host)
      }
    }
  }
  return groups.filter(g => g.items.length)
}

/**
 * The modern groups. Input (all in the classic shapes):
 *   wsNav    sections the classic shell lists for the pages (workspace sidebar, or the local sidebar's dashboard area)
 *   acctNav  sections of the Account console when the principal may use it, else null; accountTo: its entry href when the
 *            principal may open it but the sections are not offered (a delegated administrator), else null
 *   catalogTo '/context-catalog' when the classic Catalog area is offered; adminNav the R1 Admin sections when offered (else [])
 * Output: [{id, label, items: [{key, label, icon, to, toWhenOff?, debugHeld?, disabled?, reason?, title?, kids: [{label, to}]}]}],
 * empty groups dropped. A classic entry no structure row claims is returned in `unmapped` (a test pins it to none).
 */
export function buildModernNav({ wsNav = [], acctNav = null, accountTo = null, catalogTo = null, adminNav = [], flags = {}, wsAdmin = null } = {}) {
  const on = (k) => !k.flag || flags[k.flag] === true
  const byPath = new Map()
  for (const i of flat(wsNav)) if (!byPath.has(canon(i.to))) byPath.set(canon(i.to), i)
  const claimed = new Set()
  const rebase = (base, path) => (parseWsPath(base.to) ? wsPath(parseWsPath(base.to).ws, path) : path)
  const groups = []
  for (const g of STRUCTURE) {
    const items = []
    for (const row of g.items) {
      let item = null
      if (row.key === 'account') {
        // ONE Admin console. Each tab carries the group it is listed under (People and access / Organization / ...): the sidebar folds them
        // into submenus. The row opens the console home (/account; a plain install: /admin). A plain install feeds it the R1 admin sections.
        const fromAcct = (acctNav || []).some(s => (s.items || []).some(i => !i.hidden))
        const src = fromAcct ? acctNav : adminNav
        const list = (src || []).flatMap(s => (s.items || []).filter(i => !i.hidden).map(i => ({ ...i, group: s.section || null, groupTo: s.to || null })))
        if (list.length) item = { key: row.key, label: row.label, icon: row.icon, to: fromAcct ? '/account' : '/admin', kids: list.map(i => ({ label: i.label, to: i.to, ...(i.group ? { group: i.group } : {}), ...(i.groupTo ? { groupTo: i.groupTo } : {}), ...(i.tabs && i.tabs.length ? { tabs: i.tabs.map(t => ({ label: t.label, to: t.to, ...(t.navKey ? { navKey: t.navKey } : {}) })) } : {}) })), tabs: [] }
        else if (accountTo) item = { key: row.key, label: row.label, icon: row.icon, to: accountTo, kids: [], tabs: [] }
      } else {
        const hitPath = row.paths.find(p => byPath.has(p))
        const c = hitPath ? byPath.get(hitPath) : null
        if (!c && row.key === 'explore' && catalogTo) {
          // the local Catalog area is the same explorer page: one row, one name
          item = { key: row.key, label: row.label, icon: row.icon, to: catalogTo, kids: [], tabs: (row.tabs || []).filter(on).filter(k => !k.wsOnly).map(k => ({ label: k.label, to: k.path, ...(k.navKey ? { navKey: k.navKey } : {}) })) }   // no workspace shell: no Tools tab; Prompts works here
        } else if (c && (!row.requires || byPath.has(row.requires))) {
          claimed.add(hitPath)
          item = { key: row.key, label: row.label, icon: row.icon, to: c.to, kids: [], tabs: (row.tabs || []).filter(on).filter(k => !k.wsOnly || parseWsPath(c.to)).map(k => ({ label: k.label, to: rebase(c, k.path), ...(k.navKey ? { navKey: k.navKey } : {}) })) }
          for (const f of ['toWhenOff', 'debugHeld', 'disabled', 'reason', 'title']) if (c[f] != null && c[f] !== false) item[f] = c[f]
        } else if (!c && row.requires && byPath.has(row.requires)) {
          const base = byPath.get(row.requires)
          item = { key: row.key, label: row.label, icon: row.icon, to: rebase(base, row.path), kids: [], tabs: (row.tabs || []).filter(on).filter(k => !k.wsOnly || parseWsPath(base.to)).map(k => ({ label: k.label, to: rebase(base, k.path) })) }
          if (base.disabled) { item.disabled = true; item.reason = base.reason }
        }
      }
      if (item) items.push(item)
    }
    if (g.id === 'observe') items.splice(0, items.length, ...mergeMenus(items))
    if (items.length) groups.push({ id: g.id, label: g.label, items })
  }
  const unmapped = [...byPath.keys()].filter(p => !claimed.has(p))
  const hasConsole = groups.some(g => g.items.some(i => i.key === 'account' && i.kids.length))
  const also = []
  const runs = groups.flatMap(g => g.items).find(i => i.key === 'runs')
  if (runs) also.push({ label: 'Observe / Runs / Compare runs', to: rebase(runs, '/runs/compare'), icon: 'check' })   // an in-page tab of Runs: found by the palette, never a second row
  return { groups: adminArea(groups, adminEntryFor({ orgAdmin: hasConsole, wsAdmin }), also), unmapped, also }
}

/** The current item and tab for a pathname: {item key, kid href}. A tab matches exactly; an item also owns the pages below it
 *  (a run, an incident) when no tab claims them; the Overview matches only itself. */
export function currentOf(groups, pathname, debugOn = false) {
  const all = groups.flatMap(g => g.items)
  const hit = all.flatMap(i => i.kids.map(k => ({ i, k }))).find(({ k }) => k.to === pathname || (k.toWhenOff && k.toWhenOff === pathname) || (k.tabs || []).some(t => t.to === pathname || pathname.startsWith(`${t.to}/`)))
  if (hit) return { item: hit.i.key, kid: hit.k.to }
  // an in-page tab of a page: the page's row is current (the page draws its own tab strip)
  const tabHit = all.find(i => (i.tabs || []).some(t => t.to === pathname))
  if (tabHit) return { item: tabHit.key, kid: null }
  // exact item match first, then the longest item path that is a prefix
  const exact = all.find(i => i.to === pathname || (i.toWhenOff && i.toWhenOff === pathname))
  if (exact) return { item: exact.key, kid: null }
  let best = null
  for (const i of all) {
    const ws = parseWsPath(i.to)
    const base = i.to.replace(/\/+$/, '')
    if (base === '/' || (ws && ws.tail === '/')) continue                  // the Overview owns only itself
    const under = pathname === base || pathname.startsWith(`${base}/`)
    const underOff = i.toWhenOff && (pathname === i.to || pathname.startsWith(`${i.to}/`))
    if ((under || underOff) && (!best || base.length > best.base.length)) best = { key: i.key, base }
  }
  // a page below a tab (/account/users/<id>): the tab that owns it, so its submenu opens; a longer tab path beats the item's own prefix (the
  // Admin console row is /account, its tabs are below it)
  let deep = null
  for (const i of all) for (const k of i.kids) {
    const base = String(k.to).replace(/\/+$/, '')
    if (base && base !== '/' && pathname.startsWith(`${base}/`) && (!deep || base.length > deep.base.length)) deep = { item: i.key, kid: k.to, base }
  }
  if (deep && (!best || deep.base.length > best.base.length)) return { item: deep.item, kid: deep.kid }
  if (best) return { item: best.key, kid: null }
  return { item: null, kid: null }
}

/** Partition an item's tabs into consecutive runs by `group` (the Account console's submenus): [{group, kids}]. A tab list with no
 *  groups is one run with group null. Pure; the sidebar and the rail flyout both draw from it. */
export function kidRuns(kids) {
  const runs = []
  for (const k of kids || []) {
    const g = k.group || null
    const last = runs[runs.length - 1]
    if (last && last.group === g) last.kids.push(k)
    else runs.push({ group: g, kids: [k], ...(k.groupTo ? { to: k.groupTo } : {}) })
  }
  return runs
}

/** Is a submenu open? The viewer's choice (true/false) wins; with none, only the one holding the current tab is open. */
export const subgroupOpen = (saved, holds) => (saved === true || saved === false ? saved : !!holds)

/** Palette rows for the nav: every item and tab with its group, href and a plain label ("Observe / Cost / Savings"), then `also`: pages that have
 *  no sidebar row (buildModernNav returns them: Compare runs, the workspace settings of someone with no Admin entry). Never a second sidebar row. */
export function paletteRows(groups, also = []) {
  const rows = []
  for (const g of groups) for (const i of g.items) {
    if (!i.disabled) rows.push({ label: `${g.label} / ${i.label}`, to: i.to, icon: i.icon, group: 'Pages' })
    for (const k of [...i.kids, ...(i.tabs || [])]) {
      rows.push({ label: `${g.label} / ${i.label} / ${k.label}`, to: k.to, icon: i.icon, group: 'Pages' })
      for (const t of k.tabs || []) rows.push({ label: `${g.label} / ${i.label} / ${k.label} / ${t.label}`, to: t.to, icon: i.icon, group: 'Pages' })
    }
  }
  const have = new Set(rows.map(r => r.to))
  for (const a of also) if (!have.has(a.to)) rows.push({ label: a.label, to: a.to, icon: a.icon, group: 'Pages' })
  return rows
}

/** Keep only what `allowed(item)` accepts (the classic capability policy, navItemAllowed): items and tabs, empty groups dropped. */
export function allowGroups(groups, allowed) {
  return groups
    .map(g => ({ ...g, items: g.items.filter(i => allowed(i)).map(i => ({ ...i, kids: i.kids.filter(k => allowed(k)), tabs: (i.tabs || []).filter(k => allowed(k)) })) }))
    .filter(g => g.items.length)
}

/** Filter palette rows by a case-insensitive substring of the label. */
export const filterRows = (rows, q) => { const s = (q || '').trim().toLowerCase(); return s ? rows.filter(r => r.label.toLowerCase().includes(s)) : rows }
