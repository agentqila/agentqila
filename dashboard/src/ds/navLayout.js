// The one place that decides WHICH sidebar group a page belongs to and WHAT it is called. The Classic sidebars (shell.js), the
// modern shell (shell-modern/modernNav.js) and the page search all read it, so a page has one group and one label everywhere.
// Pure data + helpers (node --test). Pages keep their URLs; only the grouping and the names live here.
//
// Groups answer one question each:
//   Observe   what is happening          Overview, Runs, Compare, Incidents
//   Evaluate  is it good, did it change  Quality, Offline evaluation   (grows: Judges, Rules, Collections)
//   Govern    is it under control        Safety, Cost and savings, Audit, Enforcement coverage, Debug   (grows: Guard rules, Budgets as their own pages)
//   Context catalog  what exists and who may use it   Browse, Actions (the workspace roll-up, key control-tower; moved from Observe 2026-11-29, renamed 2026-11-29) (the explorer: agents, tools, MCP servers, skills, datasets, prompts, policies) and its Tools tab
//   Admin     who and how it is set up   Workspace settings (the page of the workspace you are in) and the ONE Admin console, whose own
//                                        groups are tasks (ADMIN_GROUPS below): People and access, Organization, Platform settings, ...

export * from './adminLayout.js'

export const NAV_GROUPS = [
  { id: 'observe', label: 'Observe', pages: ['overview', 'connect', 'runs', 'compare', 'incidents'], grows: ['Dashboards'] },
  { id: 'evaluate', label: 'Evaluate', pages: ['quality', 'offline-eval'], grows: ['Judges', 'Rules', 'Collections'] },
  { id: 'govern', label: 'Govern', pages: ['guard', 'cost', 'audit', 'coverage', 'debug'], grows: ['Guard rules', 'Budgets'] },
  // The Build group is gone (owner decision): Connect, Applications, Agents (workspace) and Projects are workspace configuration (WORKSPACE_SETUP
  // below, tabs of the Admin console's Workspaces row), Tools is a tab of Browse, Debug is a Govern row.
  // Context catalog: the catalog governs agents, tools, MCP servers, skills, datasets, prompts and policies, so it is an area of its own,
  // not an Admin row. Tabs today: Browse (the explorer; its own search box finds nodes and assets, so there is no separate Search page) and
  // Tools (the tool and MCP-server assets of the catalogs: no sidebar row of its own, see FOLDED). Later slices add their tabs HERE and in
  // modernNav ROWS['explore'].tabs: Dependencies (what uses what), Classification.
  { id: 'context-catalog', label: 'Context catalog', pages: ['explore', 'control-tower', 'tools'], grows: ['Dependencies', 'Classification'] },
  { id: 'admin', label: 'Admin', pages: ['settings', 'account'], grows: ['Roles and access views'] },
]

// key -> canonical label, classic path(s) (workspace prefix removed; the first is the preferred one) and the tabs the page owns.
export const NAV_PAGES = {
  overview: { label: 'Overview', paths: ['/'] },
  'control-tower': { label: 'Actions', paths: ['/control-tower', '/monitor'] },   // local: /control-tower, shared workspace: /monitor (one roll-up, one name)
  runs: { label: 'Runs', paths: ['/runs'] },
  incidents: { label: 'Incidents', paths: ['/incidents'] },
  debug: { label: 'Debug', paths: ['/debug'] },
  quality: { label: 'Quality', paths: ['/quality'] },   // what is observed in live traffic: Dashboard, Reliability, Checks (+ Judges, Rules, Collections, Judge log behind the judges_rules flag)
  'offline-eval': { label: 'Offline evaluation', paths: ['/offline-eval'] },   // datasets, probes, review and compare setups / runs (tabs that were Quality's 'Evaluate (offline)' group; /quality/<tab> redirects here)
  compare: { label: 'Compare runs', paths: ['/runs/compare'] },   // a tab of Runs (and the Quality tab 'Compare evaluated runs' is another page): no sidebar row while Runs is shown, see FOLDED
  guard: { label: 'Safety', paths: ['/guard'] },
  cost: { label: 'Cost and savings', paths: ['/cost'] },
  audit: { label: 'Audit', paths: ['/settings/audit'], carvedFrom: '/settings' },
  coverage: { label: 'Enforcement coverage', paths: ['/governance/coverage'] },   // what share of model calls went through governance (feature enforcement_coverage; one row, its application detail is a page below it)
  connect: { label: 'Connect an agent', paths: ['/connect'] },   // ONE name everywhere (nav, page title, links, palette); a row for every role, see roleViews ALWAYS_SHOWN
  applications: { label: 'Applications', paths: ['/connect/applications'], carvedFrom: '/connect' },
  explore: { label: 'Browse', paths: ['/context-catalog'] },   // Context catalog > Browse: the explorer. Key unchanged (role views, view_scopes). Old /catalog, /data-catalog, /explore redirect here
  agents: { label: 'Agents (workspace)', paths: ['/agents'] },
  tools: { label: 'Tools (workspace)', paths: ['/tools'] },
  projects: { label: 'Projects', paths: ['/projects'] },
  settings: { label: 'Workspace settings', paths: ['/settings'] },   // the page of the workspace you are in (a local install: its one implicit workspace); the org and instance half of the old Settings is in the Admin console
  account: { label: 'Admin console', paths: [] },                     // ONE console: the old Account console, the R1 Admin console and the instance Settings pages
}

// Workspace configuration: pages of the workspace you are in that were the Build group. They have NO sidebar group and no row of their own: the
// Admin console's Workspaces row carries them as tabs (ds/adminLayout.js ADMIN_TAB_SETS, ADMIN_PAGES navKey) and the Organization tree's
// workspace Setup tab links to them. Keys, URLs (/connect, /connect/applications, /agents, /projects and their /w/<ws>/ forms) and role-view keys
// are unchanged. `label` is the tab's name (the page's own name is NAV_PAGES[key].label).
export const WORKSPACE_SETUP = [
  { key: 'connect', label: 'Connect an agent' },
  { key: 'applications', label: 'Applications' },
  { key: 'agents', label: 'Agents' },
  { key: 'projects', label: 'Projects' },
]
export const WORKSPACE_SETUP_KEYS = WORKSPACE_SETUP.map(s => s.key).filter(k => k !== 'connect')   // Connect an agent has its own Observe row now; its Admin tab is an alias of it

// Pages that stay (route, search, role-view key, tests) but have no sidebar row of their own while the page they fold into is shown:
// Tools is the registry of tool and MCP-server assets of the catalogs, so Browse carries it as its Tools tab. Folding is by key, so
// a role view that shows Tools but not Browse keeps the Tools row.
// Sidebar menus: an expandable parent row whose children are other pages (each keeps its own key, URL and role-view key). Modern draws the
// children as the parent's submenu, Classic as indented rows under it. A child whose parent is hidden by a role view stays a row of its own.
// Actions (the workspace roll-up, key control-tower) is a Context catalog row. Debug (held requests, step through; its setup page is in the Admin console) is a Govern row.
// Compare runs is an in-page tab of Runs, so it has no row (FOLDED).
export const MENUS = { runs: [] }
export const MENU_CHILD_KEYS = Object.values(MENUS).flat()

export const FOLDED = { tools: 'explore', compare: 'runs' }

// Pages that exist at two scopes (the workspace you are in, and the whole organization). Rule 7: they are named by scope, so the two never
// share a label: "(workspace)" / "(organization)" after the page name, or, where the two pages already have different names that say their
// scope, `named` with the reason. workspace: a NAV_PAGES key; organization: an ADMIN_PAGES key. ds/navRules.test.js enforces it.
export const SCOPE_PAIRS = [
  { workspace: 'control-tower', organization: 'org-monitor', named: true, reason: '"Actions" (the roll-up of the workspace you are in, formerly "Control tower (workspace)"; key, paths and role-view keys unchanged) and "Control tower" (the whole organization; department and workspace views are tabs of each Organization tree node) already say their scope in their own words' },
  { workspace: 'agents', organization: 'agents' },
  { workspace: 'tools', organization: 'tools' },
  { workspace: 'cost', organization: 'cost', named: true, reason: '"Cost and savings" (this workspace: savings, limits, models) and "Cost and budgets" (every workspace against its budget) already say their scope in their own words' },
  { workspace: 'audit', organization: 'org-audit', named: true, reason: '"Audit" (the workspace settings audit trail) and "Organization audit" (decisions, configuration changes, evidence for auditors)' },
]

// The workspace configuration pages have no group of their own: they are Admin (tabs of Workspaces), which is what the page search and breadcrumbs say.
export const groupOfKey = (key) => (NAV_GROUPS.find(g => g.pages.includes(key)) || (WORKSPACE_SETUP_KEYS.includes(key) ? NAV_GROUPS.find(g => g.id === 'admin') : null))
export const labelOf = (key) => NAV_PAGES[key].label
export const keyOfPath = (path) => Object.keys(NAV_PAGES).find(k => NAV_PAGES[k].paths.includes(path)) || null

// The pages whose row is carved out of the page above it: that page must not light up on them (Runs on /runs/compare, Settings on
// /settings/audit, Connect on /connect/applications).
export const CARVED = Object.values(NAV_PAGES).filter(p => p.carvedFrom).reduce((m, p) => ({ ...m, [p.carvedFrom]: [...(m[p.carvedFrom] || []), ...p.paths] }), {})

/** The group (id, label) a path belongs to: the longest page path that owns it; null for a page no row owns (an alias, a detail page). */
export function groupOfPath(path) {
  let best = null
  for (const [key, p] of Object.entries(NAV_PAGES)) for (const base of p.paths) {
    const hit = base === '/' ? path === '/' : (path === base || path.startsWith(`${base}/`))
    if (hit && (!best || base.length > best.base.length)) best = { key, base }
  }
  const g = best && groupOfKey(best.key)
  return g ? { id: g.id, label: g.label, key: best.key } : null
}

/** Sections in group order from rows carrying a page `key`: [{section: label, id, collapsible, remember, defaultOpen, items}], empty groups dropped.
 *  A row of a group's own pages only: the workspace configuration pages (WORKSPACE_SETUP) have no row here. */
export function sectionsFromRows(rows) {
  return NAV_GROUPS.map(g => ({
    section: g.label, id: g.id, collapsible: true, remember: true, defaultOpen: true,
    items: g.pages.flatMap(k => rows.filter(r => r.key === k)),
  })).filter(s => s.items.length)
}
