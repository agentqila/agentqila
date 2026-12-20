import { CATALOG_LABEL, CATALOG_LABEL_PLURAL } from './ds/terms.js'
import { CONNECT_TITLE, CONNECT_TABS } from './ds/connectLabels.js'
import { labelOf, sectionsFromRows, FOLDED, CARVED, groupOfPath, adminSections, adminSearchRows, adminOffNavRows, isAdminSettingsPath, ADMIN_PATHS, ADMIN_PAGES } from './ds/navLayout.js'
import { filterAccountSections, filterSections } from './ds/roleViews.js'
// The app shell: three areas (Dashboard, Catalog, Admin), what each area's sidebar lists, breadcrumbs and the page
// search. Pure functions over the path and the catalog context, so node --test covers them without a browser.
// Every page route that existed before the shell keeps its URL; the Dashboard area owns all of them.

export const AREAS = [
  { id: 'dashboard', label: 'Dashboard', to: '/' },
  // The Catalog area is the Browse page of the Context catalog group; it has no tab of its own in the top strip. The id stays
  // for the breadcrumb root of /catalog and for old links.
  { id: 'catalog', label: 'Context catalog', to: '/context-catalog', strip: false },
  { id: 'admin', label: 'Admin', to: '/admin', adminOnly: true },
]

// CONSOLIDATED_NAV (page-consolidation step 9): the sidebar lists the 8 merged pages instead of the 29 old entries. Every old entry
// still opens its merged page through the route aliases, so setting this to false (the rollback) restores the old sidebar with
// nothing else to change. The legacy arrays are removed one release after the flip.
export const CONSOLIDATED_NAV = true

// orgWide: the page reads organization-wide data; in shared mode a principal without an org-level read sees it disabled, with the reason.
// An entry whose tabs are not all org-wide (Runs: List; Safety: Approvals) is not marked: its tabs carry the flag.
// `debugOnly`: shown only while debug mode is on. `child`: drawn as a sub-row of the entry above it. `toWhenOff`: where the row
// opens while debug mode is off (the Debug page's Setup tab); `to` is where it opens while debug mode is on (held requests).
// The rows below are grouped by ds/navLayout.js (Observe / Evaluate / Govern / Context catalog / Admin; Connect, Applications, Agents and Projects are tabs of the Admin console's Workspaces row); each row carries its page `key` and takes
// its canonical label from there, so the Classic and modern sidebars and the page search name every page the same way.
const row = (key, to, icon, extra = {}) => ({ key, to, label: labelOf(key), icon, ...extra })
const DASHBOARD_V2 = sectionsFromRows([
  row('overview', '/', 'OV', { orgWide: true }),
  row('connect', '/connect', 'CA'),   // every role: how a person gets their first agent talking to this install
  row('control-tower', '/control-tower', 'TW', { localOnly: true }),  // local mode: the one-workspace roll-up
  row('runs', '/runs', 'RU', { debugHeld: true }),
  row('incidents', '/incidents', 'IC', { orgWide: true }),
  // One top-level Debug row, always shown and open to every signed-in user (its Setup tab is documentation plus a state read; the
  // Held requests tab carries its own org-wide flag): it opens Setup while debug mode is off and Held requests while it is on.
  row('debug', '/debug', 'DG', { toWhenOff: '/debug/setup', debugHeld: true, title: 'Debug mode: held requests when it is on, how to switch it on when it is off' }),
  row('quality', '/quality', 'EV', { orgWide: true, title: 'Quality observed in live traffic: scored runs, reliability, judge calibration, production quality' }),
  row('offline-eval', '/offline-eval', 'OE', { orgWide: true, title: 'Offline evaluation: datasets, safety probes, review, and comparing setups or runs before you ship a change' }),
  row('compare', '/runs/compare', 'CR', { child: true, title: 'Two runs side by side: cost, turns, tools and what changed' }),
  row('guard', '/guard', 'GD'),
  row('cost', '/cost', 'CP', { orgWide: true }),
  row('audit', '/settings/audit', 'AU', { orgWide: true }),
  row('coverage', '/governance/coverage', 'EC'),
  row('explore', '/context-catalog', 'EX', { title: 'Browse what the catalog governs: agents, tools, MCP servers, skills, datasets, prompts and policies, by organization, catalog and namespace' }),
  row('settings', '/settings', 'ST', { orgWide: true }),
])

// The sidebar before step 9 (the rollback target, and what the legacy tests still assert).
const LEGACY_DASHBOARD = [
    { section: 'Monitoring', items: [
      { to: '/', label: 'Overview', icon: 'OV', orgWide: true },
      { to: '/runs', label: 'Runs', icon: 'RU', debugHeld: true },
      { to: '/runs/heatmap', label: 'Heatmap', icon: 'HM', orgWide: true },
      { to: '/topology', label: 'Topology', icon: 'TP', orgWide: true },
      { to: '/guard', label: 'Guard', icon: 'GD', orgWide: true },
      { to: '/debug/setup', label: 'Debug setup', icon: 'DG' },
      { to: '/anomalies', label: 'Anomalies', icon: 'AN', orgWide: true },
      { to: '/incidents', label: 'Incidents', icon: 'IC', orgWide: true },
      { to: '/evaluation', label: 'Evaluation', icon: 'EV', orgWide: true },
      { to: '/compression', label: 'Compression', icon: 'CP', orgWide: true },
      { to: '/reliability', label: 'Reliability', icon: 'RL', orgWide: true },
      { to: '/lineage', label: 'Lineage', icon: 'LN', orgWide: true },
      { to: '/insights', label: 'Insights', icon: 'IN', orgWide: true },
      { to: '/analytics', label: 'Agent analytics', icon: 'AA', orgWide: true },
      { to: '/tool-decisions', label: 'Tool decisions', icon: 'TD', orgWide: true },
      { to: '/attachments', label: 'Attachments', icon: 'AT', orgWide: true },
    ] },
    { section: 'Governance', items: [
      { to: '/compliance', label: 'Compliance', icon: 'CO', orgWide: true },
      { to: '/approvals', label: 'Approvals', icon: 'AP' },
      { to: '/changes', label: 'Change log', icon: 'CL', orgWide: true },
      { to: '/alerts', label: 'Alerts', icon: 'AL', orgWide: true },
      { to: '/security', label: 'Security', icon: 'SE', orgWide: true },
      { to: '/settings/privacy', label: 'Encryption and privacy', icon: 'PV', orgWide: true },
      { to: '/finsecops', label: 'FinSecOps', icon: 'FS', orgWide: true },
      { to: '/settings/configuration', label: 'Configuration', icon: 'CF', orgWide: true },
      { to: '/settings/telemetry', label: 'Telemetry export', icon: 'TE', orgWide: true },
    ] },
    { section: 'Tools', items: [
      { to: '/connect', label: 'Connect an agent', icon: 'CA', orgWide: true },
      { to: '/playground', label: 'Playground', icon: 'PG', orgWide: true },
      { to: '/debugger', label: 'Debugger', icon: 'DB', orgWide: true },
      { to: '/debug', label: 'Debug', icon: 'DG', orgWide: true, debugHeld: true, debugOnly: true },
      { to: '/settings', label: 'Settings', icon: 'ST', orgWide: true },
    ] },
]

export const NAV = {
  dashboard: CONSOLIDATED_NAV ? DASHBOARD_V2 : LEGACY_DASHBOARD,
  catalog: [
    { section: 'Context catalog', items: [{ to: '/context-catalog', label: 'Browse', icon: 'EX' }] },
  ],
  // ONE Admin console in every mode (ds/adminLayout.js): the R1 pages and the instance Settings pages, grouped by task
  admin: adminSections('plain'),
}

/** The sidebar as it was before step 9 (area -> sections); what flipping CONSOLIDATED_NAV to false restores. */
export const NAV_LEGACY = { ...NAV, dashboard: LEGACY_DASHBOARD }

// Page names by exact path (every route of App.jsx that has a fixed path).
export const PAGE_NAMES = {
  '/prompts': 'Prompts',
  '/control-tower': labelOf('control-tower'),
  '/': 'Overview', '/runs': 'Runs', '/runs/heatmap': 'Heatmap', '/topology': 'Topology', '/guard': 'Safety', '/traces': 'Traces', '/quality': 'Quality', '/offline-eval': labelOf('offline-eval'), '/evaluation': 'Evaluation', '/compression': 'Compression', '/reliability': 'Reliability',
  '/security': 'Security', '/budget': 'Budget', '/ab-tests': 'A/B Tests', '/playground': 'Playground',
  '/datasets': 'Datasets', '/debugger': 'Debugger', '/debug': 'Debug', '/debug/setup': 'Debug setup', '/incidents': 'Incidents', '/incidents/feed': 'Anomaly feed', '/incidents/agent': 'Flagged agent', '/debug/step': 'Step through',
  '/connect/applications': CONNECT_TABS.applications.label, '/connect/sources': CONNECT_TABS.sources.label, '/connect/routing': CONNECT_TABS.routing.label, '/connect/playground': CONNECT_TABS.playground.label, '/connect/first-agent': 'Connect your first agent', '/settings/dictionary': 'Dictionary',
  '/runs/topology': 'Topology', '/runs/lineage': 'Lineage', '/runs/traces': 'Traces', '/runs/explore': 'Run views', '/runs/compare': 'Compare runs',
  '/cost': 'Cost and savings', '/cost/savings': 'Savings', '/cost/limits': 'Limits', '/cost/agents': 'By agent', '/cost/models': 'By model', '/cost/combined': 'Combined view', '/cost/overview': 'Cost overview',
  '/governance/coverage': labelOf('coverage'),
  '/settings/audit': 'Audit', '/settings/audit/changes': 'Change log', '/settings/audit/compliance': 'Compliance', '/settings/audit/admin': 'Admin audit',
  '/guard/approvals': 'Approvals', '/guard/security': 'Security', '/guard/alerts': 'Alerts', '/guard/tools': 'Tool decisions', '/guard/attachments': 'Attachments',
  '/quality/dashboard': 'Dashboard', '/offline-eval/overview': 'Evaluation', '/offline-eval/probes': 'Safety probes', '/offline-eval/datasets': 'Datasets', '/offline-eval/review': 'Review', '/offline-eval/setups': 'Compare setups', '/offline-eval/runs': 'Compare evaluated runs', '/quality/results': 'Results', '/quality/checks': 'Checks', '/quality/reliability': 'Reliability', '/quality/judges': 'Judges', '/quality/rules': 'Rules', '/quality/collections': 'Collections', '/quality/judge-log': 'Judge log', '/ab-compare': 'A/B Compare', '/dictionary': 'Dictionary',
  '/lineage': 'Lineage', '/compliance': 'Compliance', '/changes': 'Change log', '/anomalies': 'Anomalies', '/rogue': 'Flagged agent', '/alerts': 'Alerts', '/insights': 'Insights', '/settings/configuration': 'Configuration',
  '/settings/telemetry': 'Telemetry export', '/settings/telemetry/schema': 'Telemetry schema', '/settings/privacy': 'Content privacy', '/settings/privacy/custody': 'Re-identification', '/context-analytics': 'Context Analytics',
  '/analytics': 'Agent Analytics', '/tool-decisions': 'Tool decisions', '/attachments': 'Attachments', '/approvals': 'Approvals', '/connect': CONNECT_TITLE, '/agent-run': 'Agent Runs', '/handoffs': 'Agent Handoffs',
  '/trace': 'Execution Trace', '/classic/context-analytics': 'Context Analytics (classic)',
  '/classic/agent-run': 'Agent Runs (classic)', '/classic/handoffs': 'Agent Handoffs (classic)',
  '/classic/trace': 'Execution Trace (classic)', '/finsecops': 'FinSecOps', '/settings': labelOf('settings'),
  '/context-catalog': labelOf('explore'), '/admin': 'Admin home',
  '/settings/evaluation': 'Evaluation settings', '/settings/incident-detector': 'Incident detector', '/settings/telemetry/me': 'My telemetry',
}

// The R1 admin pages are named by the console (ds/adminLayout.js): one label everywhere (breadcrumbs, search, sidebar).
for (const p of Object.values(ADMIN_PAGES)) if (p.plain && p.plain.startsWith('/admin/')) PAGE_NAMES[p.plain] = p.label

const isCatalogPath = (p) => p === '/context-catalog' || String(p).startsWith('/context-catalog/')

export function areaFor(pathname) {
  const p = pathname || '/'
  if (p === '/context-catalog' || p.startsWith('/context-catalog/')) return 'dashboard'   // Browse is a row of the Dashboard sidebar (group Context catalog)
  if (p === '/admin' || p.startsWith('/admin/') || isAdminSettingsPath(p)) return 'admin'   // the instance Settings pages are part of the one Admin console
  return 'dashboard'
}

// A tab of a merged page (plan cluster C1-C3) shows its page as a parent crumb: Dashboard > Incidents > Anomaly feed.
const TAB_PARENTS = [['/connect/', CONNECT_TITLE, '/connect'], ['/cost/', 'Cost and savings', '/cost'], ['/settings/audit/', 'Audit', '/settings/audit'], ['/guard/', 'Safety', '/guard'], ['/incidents/', 'Incidents', '/incidents'], ['/debug/', 'Debug', '/debug'], ['/quality/', 'Quality', '/quality'], ['/offline-eval/', 'Offline evaluation', '/offline-eval']]
function tabParent(path) {
  if (!Object.prototype.hasOwnProperty.call(PAGE_NAMES, path)) return null
  const hit = TAB_PARENTS.find(([prefix]) => path.startsWith(prefix))
  return hit ? { label: hit[1], to: hit[2] } : null
}

function pageName(pathname) {
  if (PAGE_NAMES[pathname]) return PAGE_NAMES[pathname]
  if (pathname.startsWith('/runs/')) return 'Run'
  if (pathname.startsWith('/span/')) return 'Span'
  if (pathname === '/profile' || pathname.startsWith('/profile/')) return 'Profile'
  if (pathname.startsWith('/context-catalog/')) return 'Browse'
  return 'Page'
}

// The path from the organization to a catalog node, [{id, name}], from the explorer nodes ([{id, name, parent}]);
// [] when the node is not among them.
export function nodePath(id, nodes) {
  const byId = new Map((nodes || []).map(n => [n.id, n]))
  const out = []
  let cur = byId.get(id)
  while (cur && out.length < 4) {
    out.unshift({ id: cur.id, name: cur.name })
    cur = cur.parent ? byId.get(cur.parent) : null
  }
  return out
}

// The crumbs of an explorer path: one per entry with an id (nodes, and an asset last: [{id, name, kind: 'asset'}]
// from GET /api/catalog/assets/{id}); a tab segment of the URL (/catalog/<id>/<tab>) is never a crumb.
function pathCrumbs(nodePath, to, { dropOrg = false } = {}) {
  const list = (Array.isArray(nodePath) ? nodePath : []).filter(n => n && typeof n.id === 'string' && n.id && !n.id.includes('/'))
  const rest = dropOrg && list.length && isOrgRoot(list[0]) ? list.slice(1) : list
  // a node with no name shows its id
  return rest.map(n => ({ label: typeof n.name === 'string' && n.name ? n.name : n.id, to: to(n.id) }))
}

/** The root of the catalog's trail is the organization itself (kind org, an id or a name that says so). */
function isOrgRoot(n) {
  return n.kind === 'org' || /^org(anization)?$/i.test(n.id) || /^organi[sz]ation$/i.test(String(n.name || '').trim())
}

// [{label, to}] from the area to the page. A catalog node path ([{id, name}], from GET /api/catalog/nodes/{id}, or
// an asset's path ending in the asset) replaces the page name on /catalog/:id[/:tab] (and follows Explore on
// /w/:ws/explore/:id[/:tab]). Inside a workspace the
// trail starts at the workspace (`workspaceName`, else its id); in the Account console at Account, with `detailName`
// naming the object of a detail page (else its id).
export function breadcrumbs(pathname, nodePath, { workspaceName, detailName, childName, shared = false, departmentName, departmentTo = '/account/departments', organizationName } = {}) {
  const inWs = parseWsPath(pathname)
  // Every workspace belongs to a department. Shared mode shows Organization > Department; a local install shows the department
  // alone (its one organization is implied); `departmentTo` '' leaves it unlinked for someone who may not open the Account console.
  if (inWs) {
    const own = shared ? ownershipCrumbs(departmentName, organizationName) : departmentName ? [{ label: departmentName, to: departmentTo }] : []
    // a catalog page reads big to small, once each: Organization > Department > Workspace > Context catalog > path > name. A local install
    // implies its organization elsewhere, but here the catalog's own trail is part of the picture, so the organization leads.
    const lead = !shared && /^\/context-catalog\//.test(inWs.tail) ? [orgCrumb(organizationName)] : []
    return [...lead, ...own, ...wsBreadcrumbs(inWs, nodePath, workspaceName)]
  }
  if (pathname === '/account' || (pathname || '').startsWith('/account/')) return accountBreadcrumbs(pathname, detailName, childName, organizationName)
  const area = AREAS.find(a => a.id === (isCatalogPath(pathname) ? 'catalog' : areaFor(pathname)))
  const crumbs = [{ label: area.label, to: area.to }]
  const nodes = area.id === 'catalog' ? pathCrumbs(nodePath, id => `/context-catalog/${id}`, { dropOrg: true }) : []
  // outside a workspace the trail is Organization > Context catalog > path > name (the catalog's root is the organization: it leads, once)
  if (nodes.length) return [orgCrumb(organizationName), ...crumbs, ...nodes]
  if (pathname.startsWith('/runs/')) crumbs.push({ label: 'Runs', to: '/runs' })
  const parent = tabParent(pathname)
  if (parent) crumbs.push(parent)
  crumbs.push({ label: pageName(pathname), to: pathname })
  return crumbs
}

const SETTINGS_TABS = { general: 'General', members: 'Members', catalogs: 'Catalogs', tokens: 'Tokens' }

// Workspace pages that exist only under /w/<ws> (no unprefixed route, so not in PAGE_NAMES or the page search).
const WS_PAGE_NAMES = { '/prompts': 'Prompts', '/tools': labelOf('tools'), '/agents': labelOf('agents'), '/projects': 'Projects', '/monitor': labelOf('control-tower') }

// Account sections whose second segment is a tab, not an object id (/account/tools/:tab?, /account/cost/:tab?).
const ACCOUNT_TABS = {
  tools: { registry: 'Tool directory', access: 'Access', policy: 'Policy' },
  agents: { a2a: 'A2A gateway' },
  cost: { overview: 'Overview', budgets: 'Budgets', reconciliation: 'Reconciliation', settings: 'Settings' },
  privacy: { custody: 'Re-identification' },
  telemetry: { schema: 'Telemetry schema', me: 'My telemetry' },
}

// The tabs of a workspace's cost detail (/account/cost/w/:ws/:tab?, slice 4 spec 7.3).
const COST_WS_TABS = { principals: 'Principals', models: 'Models', daily: 'Daily' }

function titleCase(s) {
  return s ? s.charAt(0).toUpperCase() + s.slice(1) : s
}

function wsBreadcrumbs({ ws, tail }, nodePath, workspaceName) {
  const at = t => wsPath(ws, t)
  const crumbs = [{ label: workspaceName || ws, to: at('/') }]
  const [, first, second] = tail.split('/')
  if (first === 'context-catalog') {
    crumbs.push({ label: 'Context catalog', to: at('/context-catalog') })
    if (second) crumbs.push(...pathCrumbs(nodePath, id => at(`/context-catalog/${id}`), { dropOrg: true }))
    return crumbs
  }
  if (first === 'settings') {
    crumbs.push({ label: labelOf('settings'), to: at('/settings') })
    if (second) crumbs.push({ label: SETTINGS_TABS[second] || titleCase(second), to: at(`/settings/${second}`) })
    const third = tail.split('/')[3]
    if (second === 'audit' && third && PAGE_NAMES[`/settings/audit/${third}`]) crumbs.push({ label: PAGE_NAMES[`/settings/audit/${third}`], to: at(`/settings/audit/${third}`) })
    return crumbs
  }
  if (first === 'runs' && second) crumbs.push({ label: 'Runs', to: at('/runs') })
  const parent = tabParent(tail)
  if (parent) crumbs.push({ label: parent.label, to: at(parent.to) })
  crumbs.push({ label: WS_PAGE_NAMES[tail] || pageName(tail), to: at(tail) })
  return crumbs
}

// The ownership tree above a workspace (shared mode): Organization > <Department> > the workspace. The department comes
// only from the stored mapping (the workspace summary's department_name); unknown, the step is left out.
// The first crumb is the organization's own name once it has one ("ORGANIZATION Acme"), else the bare word: the seed placeholder and an
// empty name are not names (ds/orgTree.js orgNamed).
const ORG_CRUMB = { label: 'Organization', to: '/account' }
export const orgCrumb = (organizationName) => {
  const n = String(organizationName || '').trim()
  return n && n !== 'Organization' ? { label: `ORGANIZATION ${n}`, to: '/account' } : ORG_CRUMB
}
export function ownershipCrumbs(departmentName, organizationName) {
  const crumbs = [orgCrumb(organizationName)]
  if (departmentName) crumbs.push({ label: departmentName, to: '/account/departments' })
  return crumbs
}

// The Account console is the organization's console, so its crumbs start at Organization. Catalog pages follow the data
// tree: Organization > Catalogs > <Catalog> > <Namespace> (/account/catalogs/:catalog/schemas/:namespace).
function accountBreadcrumbs(pathname, detailName, childName, organizationName) {
  const crumbs = [orgCrumb(organizationName)]
  const [, , section, id, tab, sub] = pathname.split('/')
  if (!section) return crumbs
  if (section === 'catalogs') {
    crumbs.push({ label: 'Catalog settings', to: '/account/catalogs' })
    if (!id) return crumbs
    crumbs.push({ label: detailName || id, to: `/account/catalogs/${id}` })
    if (tab === 'schemas' && sub) crumbs.push({ label: childName || sub, to: `/account/catalogs/${id}/schemas/${sub}` })
    else if (tab) crumbs.push({ label: titleCase(tab), to: `/account/catalogs/${id}/${tab}` })
    return crumbs
  }
  const item = ACCOUNT_ITEMS.find(i => i.to === `/account/${section}`)
  crumbs.push({ label: item ? item.label : titleCase(section), to: `/account/${section}` })
  if (section === 'cost' && id === 'w') {
    const ws = tab
    const sub = pathname.split('/')[5]
    if (!ws) return crumbs
    crumbs.push({ label: detailName || ws, to: `/account/cost/w/${ws}` })
    if (sub) crumbs.push({ label: COST_WS_TABS[sub] || titleCase(sub), to: `/account/cost/w/${ws}/${sub}` })
    return crumbs
  }
  const tabs = ACCOUNT_TABS[section]
  if (tabs && id) {
    crumbs.push({ label: tabs[id] || titleCase(id), to: `/account/${section}/${id}` })
    return crumbs
  }
  if (id) crumbs.push({ label: detailName || id, to: `/account/${section}/${id}` })
  if (id && tab) crumbs.push({ label: titleCase(tab), to: `/account/${section}/${id}/${tab}` })
  return crumbs
}

// The areas a principal may open: Admin only for the admin role.
export function areasFor(ctx) {
  const admin = ctx && ctx.role === 'admin'
  return AREAS.filter(a => a.strip !== false && (!a.adminOnly || admin))
}

// Where `/` should send this principal instead of the org-wide Overview (shared mode without org-level read), or null.
export function homeRedirect(ctx, pathname) {
  return pathname === '/' && ctx && ctx.mode === 'shared' && !ctx.org_wide ? '/runs' : null
}

// The sidebar sections of an area. In shared mode an org-wide page is shown disabled, with the reason, for a
// principal without org-level read (the server answers 403 org_wide_view for it anyway).
// `view`: the person's role view (GET /api/me/view, ds/roleViews.js); it narrows the sections only when the server says it
// applies (flag on and a restricted role), otherwise this is exactly what it was.
// Pages that belong to a feature switched off for this install or workspace (the Feature Map flag the catalog context carries; `false` only
// when the server says so, so an older context still lists the page): their row is not listed.
const FEATURE_PAGES = { coverage: 'enforcement_coverage' }
const withoutOffFeatures = (sections, ctx) => (ctx ? sections.map(s => ({ ...s, items: s.items.filter(i => !(FEATURE_PAGES[i.key] && ctx[FEATURE_PAGES[i.key]] === false)) })).filter(s => s.items.length) : sections)

export function navFor(area, ctx, nav = NAV, view = null) {
  const limited = ctx && ctx.mode === 'shared' && !ctx.org_wide
  const shared = !!ctx && ctx.mode === 'shared'
  return foldRows(filterSections(withoutOffFeatures(nav[area] || [], ctx).map(s => ({
    ...s,
    items: s.items.filter(i => !(i.localOnly && shared)).map(i => (limited && i.orgWide
      ? { ...i, disabled: true, reason: 'Organization-wide view: ask an admin' }
      : { ...i, disabled: false })),
  })), view))
}

/** True when `pathname` belongs to a row carved out of the row `to` (Compare runs under Runs, Audit under Settings, Applications under
 *  Connect): the carved-from row must not light up there. Workspace prefixes are ignored. */
export function carvedOut(to, pathname) {
  const tail = (p) => { const w = parseWsPath(p); return w ? w.tail : String(p || '') }
  const list = CARVED[tail(to)]
  const here = tail(pathname)
  return !!list && list.some(c => here === c || here.startsWith(`${c}/`))
}

/** A row's `end` flag for NavLink: exact only when a LATER row lives below it that is not carved out of it (the Overview). */
export const rowIsExact = (all, to) => all.some(o => o.to !== to && o.to.startsWith(`${to}/`) && !carvedOut(to, o.to))

// Page and catalog-node search for Ctrl+K: case-insensitive substring, pages first, at most `limit` results. With
// `ws` (shared mode) a node opens in that workspace's explorer (/w/<ws>/context-catalog/<id>) instead of /context-catalog/<id>.
// `adminMode` ('shared' | 'local' | 'plain', adminModeOf): an admin also finds the Admin console pages by name, at the URL of their mode; the older
// page-name entries for those URLs give way to them (one label, one hit). Without it the search is what it was.
export function searchPages(query, { isAdmin = false, nodes = [], limit = 8, ws = null, adminMode = null } = {}) {
  const q = (query || '').trim().toLowerCase()
  if (!q) return []
  const consolePages = isAdmin && adminMode ? adminSearchRows(adminMode).filter(r => r.label.toLowerCase().includes(q))
    .map(r => ({ type: 'page', label: r.label, path: r.to, icon: 'PG', sub: 'Admin console' })) : []
  const pages = Object.entries(PAGE_NAMES)
    .filter(([path]) => !(isAdmin && adminMode && ADMIN_PATHS.has(path)))
    .filter(([path]) => isAdmin || areaFor(path) !== 'admin')
    .filter(([path, name]) => name.toLowerCase().includes(q) || path.toLowerCase().includes(q))
    .map(([path, name]) => ({ type: 'page', label: name, path, icon: 'PG',
                              sub: (groupOfPath(path) || {}).label || AREAS.find(a => a.id === areaFor(path)).label }))
  const nodePage = id => (ws ? wsPath(ws, `/context-catalog/${id}`) : `/context-catalog/${id}`)
  const found = (Array.isArray(nodes) ? nodes : [])
    .filter(n => n && typeof n.id === 'string' && n.id && typeof n.name === 'string' && n.name.toLowerCase().includes(q))
    .map(n => ({ type: n.kind, label: n.name, path: nodePage(n.id), icon: n.kind === 'namespace' ? 'NS' : 'CT' }))
  return [...pages, ...consolePages, ...found].slice(0, limit)
}

// ---- Workspaces (spec 7.1): workspace pages live under /w/<workspace id>/...; the Account console under /account.

// `/w/<ws><tail>`; the Overview (tail `/` or none) is `/w/<ws>` itself.
export function wsPath(ws, tail = '/') {
  const t = !tail || tail === '/' ? '' : (tail.startsWith('/') ? tail : `/${tail}`)
  return `/w/${ws}${t}`
}

// {ws, tail} for a /w/<ws>[/...] path (tail `/` for the Overview), else null.
export function parseWsPath(pathname) {
  if (typeof pathname !== 'string') return null
  const m = /^\/w\/([^/]+)(\/.*)?$/.exec(pathname)
  if (!m) return null
  const tail = m[2] && m[2] !== '/' ? m[2].replace(/\/+$/, '') || '/' : '/'
  return { ws: m[1], tail }
}

const DEFAULT_WS = 'ws_default'

// Unprefixed paths that are not workspace pages: they keep their URL in shared mode too.
function staysUnprefixed(p) {
  return ['/account', '/admin', '/login', '/profile'].some(x => p === x || p.startsWith(`${x}/`))
}

function wsIds(workspaces) {
  return (Array.isArray(workspaces) ? workspaces : []).map(w => (w && typeof w === 'object' ? w.id : w)).filter(Boolean)
}

// The explorer's one route (Context catalog > Browse), in local mode and under /w/<ws>. Its older paths all redirect to it, keeping the id, tab, query and hash.
export const CATALOG_BASE = '/context-catalog'
export const OLD_EXPLORER = ['/catalog', '/data-catalog', '/explore']

// Where an old-style URL goes (spec 7.1 table), as path + search + hash, or null to render the URL as it is.
// local: unprefixed URLs render as today; /w/ws_default/<p> -> /<p> (explore back to /catalog); any other
// workspace renders "Workspace not found". shared: an unprefixed page URL is replaced by the same page in the
// remembered workspace (when it is still mine) or my first one, /catalog[/<id>[/<tab>]] -> /explore[/<id>[/<tab>]]
// (a node or asset id, and the tab segment, kept both ways); with no
// workspace, null (the page shows the empty state).
export function legacyRedirect(pathname, search = '', hash = '', { mode, remembered, workspaces } = {}) {
  const p = pathname || '/'
  const keep = `${search || ''}${hash || ''}`
  const inWs = parseWsPath(p)
  if (mode !== 'shared') {
    const unprefixed = OLD_EXPLORER.slice(0, 2).find(b => p === b || p.startsWith(`${b}/`))
    if (unprefixed) return `${CATALOG_BASE}${p.slice(unprefixed.length)}${keep}`
    if (!inWs || inWs.ws !== DEFAULT_WS) return null
    const t = inWs.tail
    const old = OLD_EXPLORER.find(b => t === b || t.startsWith(`${b}/`))
    const back = old ? `${CATALOG_BASE}${t.slice(old.length)}` : t
    return `${back}${keep}`
  }
  if (inWs) {
    const old = OLD_EXPLORER.find(b => inWs.tail === b || inWs.tail.startsWith(`${b}/`))
    return old ? `${wsPath(inWs.ws, `${CATALOG_BASE}${inWs.tail.slice(old.length)}`)}${keep}` : null
  }
  if (staysUnprefixed(p)) return null
  // The instance Settings pages (Configuration, Evaluation, Telemetry, Privacy) are pages of the Admin console in shared mode: they had no
  // workspace route, so their old URLs (and the tab strip of the page) were dead.
  const inst = /^\/settings\/(configuration|evaluation|incident-detector|telemetry|privacy)(\/.*)?$/.exec(p)
  if (inst) return `/account/${inst[1]}${inst[2] || ''}${keep}`
  const ids = wsIds(workspaces)
  if (!ids.length) return null
  const ws = ids.includes(remembered) ? remembered : ids[0]
  // A bare `/w` or `/w/` (no workspace id) opens the workspace's Overview rather than a page called "w".
  const bareW = p === '/w' || /^\/w\/+$/.test(p)
  const oldBase = OLD_EXPLORER.concat(CATALOG_BASE).find(b => p === b || p.startsWith(`${b}/`))
  const tail = bareW ? '/' : (oldBase ? `${CATALOG_BASE}${p.slice(oldBase.length)}` : p)
  return `${wsPath(ws, tail)}${keep}`
}

// A failed GET /api/workspaces in shared mode: true when the server simply has no workspaces to offer (an older
// server answers 404, no database 503, or the request never reached it) and the shell keeps the R1 app, where
// requests carry no X-CC-Workspace and the server still decides on each one; false for any other failure (403, 500,
// …), which the shell shows as an error instead of silently changing the app.
export function keepsR1App(error) {
  const status = error && typeof error.status === 'number' ? error.status : null
  return status === null || status === 404 || status === 503
}

// The key of a workspace's routed subtree: it changes with the workspace and the scope epoch, so a switch unmounts every
// page of the previous workspace (no row, state or in-flight answer of it survives into the new one).
export function wsViewKey(ws, epoch) {
  return `${ws || ''}#${epoch || 0}`
}

// An answer read for `requestedWs` is for the page only while that is still the workspace in force; a late answer of the
// previous workspace is dropped.
export function isCurrentWorkspaceAnswer(requestedWs, currentWs) {
  return !requestedWs || requestedWs === currentWs
}

// The same page in another workspace (spec 7.5); a run page goes to the Runs list (the run is not in the new one).
export function switchTarget(pathname, newWs) {
  const inWs = parseWsPath(pathname)
  let tail = inWs ? inWs.tail : (pathname || '/')
  if (!inWs && staysUnprefixed(tail)) tail = '/'
  if (tail.startsWith('/runs/')) tail = '/runs'
  return wsPath(newWs, tail)
}

// The workspace sidebar (shared mode): the same 8 pages as the local sidebar, then a collapsible Workspace group (Explore, Tools, Agents,
// Projects) = 9 top-level rows. `collapsible`: the group header is a toggle (components/AppShell.jsx); it opens by itself when the current
// page is one of its items.
export function workspaceNav(ws) {
  if (!CONSOLIDATED_NAV) return workspaceNavLegacy(ws)
  const at = (key, tail, icon, extra = {}) => row(key, wsPath(ws, tail), icon, extra)
  return sectionsFromRows([
    at('overview', '/', 'OV'),
    at('connect', '/connect', 'CA'),
    at('control-tower', '/monitor', 'TW', { title: 'Roll-up health of this workspace: applications, agents, runs, cost, policy and alerts' }),
    at('runs', '/runs', 'RU'),
    at('incidents', '/incidents', 'IC'),
    at('debug', '/debug', 'DG', { toWhenOff: wsPath(ws, '/debug/setup'), debugHeld: true, title: 'Debug mode: held requests when it is on, how to switch it on when it is off' }),
    at('quality', '/quality', 'EV', { title: 'Quality observed in live traffic: scored runs, reliability, judge calibration, production quality' }),
    at('offline-eval', '/offline-eval', 'OE', { title: 'Offline evaluation: datasets, safety probes, review, and comparing setups or runs before you ship a change' }),
    at('compare', '/runs/compare', 'CR', { child: true, title: 'Two runs side by side: cost, turns, tools and what changed' }),
    at('guard', '/guard', 'GD'),
    at('cost', '/cost', 'CP'),
    at('audit', '/settings/audit', 'AU'),
    at('coverage', '/governance/coverage', 'EC'),
    at('explore', '/context-catalog', 'EX'),
    at('tools', '/tools', 'TL'),   // folded into Browse (its Tools tab), see foldRows
    at('settings', '/settings', 'ST'),
  ])
}

/** The workspace sidebar before step 9 (the rollback target). */
export function workspaceNavLegacy(ws) {
  return [
    { section: 'Monitoring', items: [
      { to: wsPath(ws, '/'), label: 'Overview', icon: 'OV' },
      { to: wsPath(ws, '/runs'), label: 'Runs', icon: 'RU' },
      { to: wsPath(ws, '/guard'), label: 'Guard', icon: 'GD' },
      { to: wsPath(ws, '/anomalies'), label: 'Anomalies', icon: 'AN' },
      { to: wsPath(ws, '/incidents'), label: 'Incidents', icon: 'IC' },
      { to: wsPath(ws, '/evaluation'), label: 'Evaluation', icon: 'EV' },
      { to: wsPath(ws, '/compression'), label: 'Compression', icon: 'CP' },
      { to: wsPath(ws, '/reliability'), label: 'Reliability', icon: 'RL' },
      { to: wsPath(ws, '/insights'), label: 'Insights', icon: 'IN' },
    ] },
    { section: 'Governance and Tools', items: [
      { to: wsPath(ws, '/security'), label: 'Security', icon: 'SE' },
      { to: wsPath(ws, '/finsecops'), label: 'FinSecOps', icon: 'FS' },
      { to: wsPath(ws, '/connect'), label: 'Connect an agent', icon: 'CA' },
      { to: wsPath(ws, '/playground'), label: 'Playground', icon: 'PG' },
      { to: wsPath(ws, '/context-catalog'), label: 'Browse', icon: 'EX' },
      { to: wsPath(ws, '/tools'), label: 'Tools', icon: 'TL' },
      { to: wsPath(ws, '/agents'), label: 'Agents', icon: 'AG' },
      { to: wsPath(ws, '/projects'), label: 'Projects', icon: 'PJ' },
      { to: wsPath(ws, '/settings'), label: 'Settings', icon: 'ST' },
    ] },
  ]
}

// The Admin console sidebar (shared mode, org admins): six task groups from ds/adminLayout.js (People and access, Organization, Connections, Directories and policy,
// Platform settings, Security, data and compliance; plus the Get started row above them), each page in exactly one. Only the
// group holding the open page starts open; the viewer's choice is remembered (`remember`). It also lists the instance Settings pages
// (Configuration, Evaluation settings, Content privacy, Re-identification, Telemetry) that used to be tabs of Settings. The roll-up is
// "Control tower" for the workspace roll-up ("Organization control tower" for the whole organization); the org cost page is "Organization cost and budgets" (the workspace page is "Cost and savings").
const ACCOUNT_SECTIONS = adminSections('shared')
const ACCOUNT_ITEMS = [...ACCOUNT_SECTIONS.flatMap(s => s.items), ...adminOffNavRows('shared')]

export const accountNav = ACCOUNT_SECTIONS

// ---- Local install with the workspace shell (CC_LOCAL_WORKSPACES on, ds/workspaceMode.js) ----

// The Admin console of a local install with workspaces: one organization, local accounts, no identity provider. The items whose backend
// is shared-only on a local install (Identity, Connectors, Gateways, Data plane) stay listed, so their page can say why. The instance
// Settings pages keep their /settings URLs and are drawn inside it; the Workspace settings row owns /settings itself and Control tower is
// the Observe row. Tools, Capabilities and Agents (A2A gateway) need the hosted control plane and are not listed; their URLs still open
// and explain.
const LOCAL_ACCOUNT = adminSections('local')

/** The Account sidebar: the shared one in shared mode; in a local install with workspaces its local variant for an admin and
 * nothing for anyone else (the Account area is the administrator's; the server answers 403 account_only to the rest). */
export function accountNavFor(ctx, view = null) {
  if (!ctx || ctx.mode !== 'local') return filterAccountSections(accountNav, view)
  if (ctx.workspace_ui !== true || ctx.role !== 'admin') return []
  return filterAccountSections(LOCAL_ACCOUNT, view)
}

/** The workspace sidebar: `workspaceNav(ws)`; in a local install the Control tower row (the local roll-up) takes the place of the workspace
 * roll-up row: one page, one name, one position (Context catalog, after Browse). */
// A folded page (ds/navLayout.js FOLDED: Tools under Browse) has no sidebar row while the page it folds into is in the sidebar, because
// that page links to it. It keeps its row when the role view hides the host page, so no role loses a page it was granted.
function foldRows(sections) {
  const keys = new Set(sections.flatMap(s => s.items.map(i => i.key)))
  const gone = Object.keys(FOLDED).filter(k => keys.has(FOLDED[k]))
  return gone.length ? sections.map(s => ({ ...s, items: s.items.filter(i => !gone.includes(i.key)) })).filter(s => s.items.length) : sections
}

export function workspaceNavFor(ws, ctx, view = null) {
  const nav = workspaceNav(ws)
  if (!ctx || ctx.mode !== 'local' || ctx.workspace_ui !== true) return foldRows(filterSections(withoutOffFeatures(nav, ctx), view))
  return foldRows(filterSections(withoutOffFeatures(nav, ctx).map(s => ({ ...s, items: s.items.map(i => (i.key === 'control-tower' ? { ...i, to: '/control-tower', icon: 'TW', title: undefined } : i)) })), view))
}
