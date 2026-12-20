// The Admin console: ONE console (was the Account console, the R1 Admin console and the instance half of Settings). Re-exported by
// ds/navLayout.js, the one place the sidebars read. Pure data + helpers (node --test).
//
// Groups are TASKS; each page carries its SCOPE as data (a tag in the console home and the row's tooltip), not a second tree.
// A page has a path per mode: `shared` (org with workspaces), `local` (local install with the workspace shell), `plain` (the R1 app);
// a mode without a path does not list the page. The Classic Account sidebar, the local sidebars, the modern Admin console row, the page
// search and the console home all read this.

export const SCOPES = { organization: 'Organization', department: 'Department', instance: 'Instance', workspace: 'Workspace', personal: 'Personal' }

// Groups and pages follow the setup order of crates/cc-policy/src/admin_flow.rs (people, access, structure, models, connectors, review,
// extensions, data out); ds/adminOrder.test.js ties the order to that table through adminFlow.fixture.json. The console still opens on the
// Organization tree (the group `home`, ds/adminHome.js), not on the first group.
export const ADMIN_GROUPS = [
  // 'start' is a single row above every group (no heading, not collapsible): Get started.
  { id: 'start', label: '', about: 'The setup checklist.', pages: ['get-started'] },
  { id: 'people', label: 'People and access', about: 'Single sign-on, who can sign in, what they may do, and the periodic review of it.', pages: ['identity', 'users', 'groups', 'roles', 'grants', 'tokens', 'access-reviews'] },
  { id: 'organization', label: 'Organization', home: 'organization-tree', about: 'How the organization is shaped: the tree (the console opens on it; each node has Monitor and Cost tabs), the organization setup, departments, workspaces and catalogs.', pages: ['organization-tree', 'org-settings', 'departments', 'workspaces', 'collections', 'cost', 'org-monitor'] },   // 'cost' and 'org-monitor' have no sidebar row (ADMIN_OFF_NAV): the tree's Cost and Monitor tabs link to them
  { id: 'connections', label: 'Connections', about: 'Models, data sources, alert destinations and gateways this organization connects to.', pages: ['model-connections', 'connectors', 'integrations', 'gateways', 'workspace-clients', 'workspace-applications', 'workspace-agents', 'workspace-projects'] },   // the last four are workspace configuration, tabs of 'workspaces' (ADMIN_TAB_SETS; in a plain install Applications is a row here): no rows of their own
  { id: 'directories', label: 'Directories and policy', about: 'What is listed in the organization (agents, tools, CapMesh capabilities) and the policy that governs it.', pages: ['agents', 'tools', 'capabilities', 'namespaces', 'budgets'] },
  { id: 'platform', label: 'Platform settings', about: 'How this install behaves: the incident detector, the instance settings (configuration, evaluation, telemetry, content privacy, re-identification), features, extensions, debug mode.', pages: ['setup', 'incident-detector', 'configuration', 'features', 'extensions', 'debug-setup', 'telemetry', 'telemetry-schema', 'telemetry-me', 'privacy', 'evaluation-settings', 'custody'] },   // the last six are tabs of 'configuration' (ADMIN_TAB_SETS): no rows of their own
  { id: 'security', label: 'Security, data and compliance', about: 'The agentic security posture, compliance, the audit trail, and where data is stored and reconciled.', pages: ['agentic-posture', 'compliance-frameworks', 'org-audit', 'admin-audit', 'data-plane', 'reconciliation', 'dictionary'] },
]

// Console pages that are reachable (URL, page search, breadcrumbs, the tree tab's "Open full page" link) but have no sidebar row: the
// Organization tree's Cost and Monitor tabs are their entry points.
// The Organization tree has no row either: the Organization group heading is its link (group `home`).
export const ADMIN_OFF_NAV = ['cost', 'org-monitor', 'organization-tree']

// Sets of console pages that are ONE page with a horizontal tab strip (pages/settings/SettingsPages.jsx SettingsTabs): the sidebar keeps ONE row
// for the whole set (the host, labelled by the set) and the other members are its in-page tabs, never sidebar rows. Every member keeps its URL,
// its page key (role views, search, the guide) and its label as a page; only the sidebar row is shared. `members` are in tab order.
export const ADMIN_TAB_SETS = [
  { host: 'configuration', label: 'Instance settings', about: 'Configuration, evaluation settings, telemetry export and schema, content privacy and re-identification, as tabs of one page.',
    members: ['configuration', 'telemetry', 'telemetry-schema', 'telemetry-me', 'privacy', 'evaluation-settings', 'custody'] },
  // Workspace configuration (the dissolved Build group): the Workspaces row carries Clients (connect a client), Applications, Agents and Projects
  // of the workspace you are in as tabs, in the order of the workspace Setup tab of the Organization tree. `modes` = where the set applies; a plain
  // install has no Workspaces page: there Connect an agent is its own Observe row and Applications is a plain Admin row.
  { host: 'workspaces', label: 'Workspaces', modes: ['shared', 'local'], about: 'Create, archive and open a workspace; each has its own Settings, and its Clients, Applications, Agents and Projects as tabs.',
    members: ['workspaces', 'workspace-clients', 'workspace-applications', 'workspace-agents', 'workspace-projects'] },
]

export const ADMIN_PAGES = {
  'get-started': { label: 'Get started', icon: 'PG', scope: 'personal', about: 'A checklist to set this install up: sign-in, first agent, model, alerts, people, first run.', shared: '/account/get-started', local: '/account/get-started' },
  users: { label: 'Users', icon: 'US', scope: 'organization', about: 'Accounts, their roles and status.', shared: '/account/users', local: '/account/users', plain: '/admin/users' },
  groups: { label: 'Groups', icon: 'GR', scope: 'organization', about: 'Sets of people that hold access together.', shared: '/account/groups', local: '/account/groups' },
  roles: { label: 'Roles', icon: 'RL', scope: 'organization', about: 'What each role may do; custom roles and their history.', shared: '/account/roles', local: '/account/roles' },
  tokens: { label: 'Tokens', icon: 'TK', scope: 'organization', about: 'Workspace tokens: who holds one, when it expires, revoke.', shared: '/account/tokens', local: '/account/tokens' },
  grants: { label: 'Grants', icon: 'GT', scope: 'organization', about: 'Who may do what on a node of the data tree.', plain: '/admin/grants' },
  'organization-tree': { label: 'Tree', icon: 'OT', scope: 'organization', about: 'The shape of the organization: departments and workspaces, who is in each, and where every setting comes from.', shared: '/account/organization', local: '/account/organization' },
  'org-monitor': { label: 'Control tower', icon: 'TW', scope: 'organization', about: 'Organization control tower: roll-up health of the whole organization. Department and workspace views are tabs of each node in the Organization tree.', shared: '/account/monitor' },
  departments: { label: 'Departments', icon: 'DP', scope: 'department', about: 'Departments, their administrators and setup.', shared: '/account/departments', local: '/account/departments' },
  workspaces: { label: 'Workspaces', icon: 'WS', scope: 'workspace', about: 'Create, archive and open a workspace; each has its own Settings.', shared: '/account/workspaces', local: '/account/workspaces' },
  collections: { label: 'Catalog settings', icon: 'CT', scope: 'organization', about: 'Who administers catalogs, which workspaces may use which assets, and default policies. Browsing lives in Context catalog.', aboutLink: { label: 'Open Context catalog', to: '/context-catalog' }, shared: '/account/catalogs', local: '/account/catalogs' },
  cost: { label: 'Cost and budgets', icon: 'CO', scope: 'organization', about: 'Spend per workspace against its budget; reconciliation. Department and workspace views are tabs of each node in the Organization tree.', shared: '/account/cost', local: '/account/cost' },
  namespaces: { label: 'Namespaces', icon: 'NS', scope: 'organization', about: 'Team areas inside a catalog.', plain: '/admin/namespaces' },
  budgets: { label: 'Budgets', icon: 'BU', scope: 'organization', about: 'Spend limits per namespace.', plain: '/admin/budgets' },
  'org-settings': { label: 'Setup', icon: 'ST', scope: 'organization', about: 'Step-by-step organization setup: proxy URL, tokens, safety, cost, quality, privacy and auditors.', shared: '/account/settings' },
  setup: { label: 'Deployment setup', icon: 'SU', scope: 'instance', about: 'Deployment mode, preset and adopters: the choices `aq quickstart` made, changed here or with `aq`.', shared: '/account/setup', local: '/account/setup' },
  features: { label: 'Features', icon: 'FT', scope: 'instance', about: 'Switch optional features on or off for this install.', shared: '/account/features', local: '/account/features' },
  configuration: { label: 'Configuration', icon: 'CF', scope: 'instance', about: 'Where each setting is set, its value and level; edit the safe ones.', shared: '/account/configuration', local: '/settings/configuration', plain: '/settings/configuration' },
  'evaluation-settings': { label: 'Evaluation settings', icon: 'EV', scope: 'instance', about: 'Judging ceiling and evaluation limits.', shared: '/account/evaluation', local: '/settings/evaluation', plain: '/settings/evaluation' },
  'incident-detector': { label: 'Incident detector', icon: 'IT', scope: 'instance', about: 'Turn the incident detector on, how often it checks, and where it sends an alert.', shared: '/account/incident-detector', local: '/settings/incident-detector', plain: '/settings/incident-detector' },
  'debug-setup': { label: 'Debug setup', icon: 'DG', scope: 'instance', about: 'What debug mode does to live requests, who may use it, and how to switch it on.', shared: '/debug/setup', local: '/debug/setup', plain: '/debug/setup' },
  privacy: { label: 'Content privacy', icon: 'PV', scope: 'instance', about: 'What content is stored, encryption keys, page-view counting.', shared: '/account/privacy', local: '/settings/privacy', plain: '/settings/privacy' },
  custody: { label: 'Re-identification', icon: 'SE', scope: 'instance', about: 'Custodian approvals to re-identify a pseudonymised person.', shared: '/account/privacy/custody', local: '/settings/privacy/custody', plain: '/settings/privacy/custody' },
  'access-reviews': { label: 'Access reviews', icon: 'AR', scope: 'organization', about: 'Periodic reviews of who holds which access.', shared: '/account/access-reviews', local: '/account/access-reviews' },
  'compliance-frameworks': { label: 'Compliance frameworks', icon: 'CF', scope: 'organization', about: 'Enable GDPR, SOC 2, HIPAA, ISO 27001 or EU AI Act, scan, and see readiness per control.', shared: '/account/compliance-frameworks', local: '/account/compliance-frameworks' },
  'agentic-posture': { label: 'Agentic security posture', icon: 'AP', scope: 'organization', about: 'Concrete checks of how this install limits agent risks (tools, identity, agent traffic, spend), mapped to the OWASP agentic risk list. A posture check, not a compliance framework.', shared: '/account/agentic-posture', local: '/account/agentic-posture' },
  'org-audit': { label: 'Organization audit', icon: 'AU', scope: 'organization', about: 'Audit views for auditors: decisions, configuration changes, evidence.', shared: '/account/audit', local: '/account/audit' },
  'admin-audit': { label: 'Admin activity', icon: 'AU', scope: 'organization', about: 'Everything admins changed.', plain: '/admin/audit' },
  telemetry: { label: 'Telemetry export', icon: 'TE', scope: 'instance', about: 'Whether anything leaves this install, where to, and which fields.', shared: '/account/telemetry', local: '/settings/telemetry', plain: '/settings/telemetry' },
  'telemetry-schema': { label: 'Telemetry schema', icon: 'TS', scope: 'instance', about: 'The field catalogue the export may carry.', shared: '/account/telemetry/schema', local: '/settings/telemetry/schema', plain: '/settings/telemetry/schema' },
  'telemetry-me': { label: 'My telemetry', icon: 'TM', scope: 'personal', about: 'What is sent about you, and your choice.', shared: '/account/telemetry/me', local: '/settings/telemetry/me', plain: '/settings/telemetry/me' },
  'data-plane': { label: 'Data plane', icon: 'DL', scope: 'instance', about: 'Where run data is stored and how it is retained.', shared: '/account/data-plane', local: '/account/data-plane' },
  reconciliation: { label: 'Reconciliation', icon: 'RC', scope: 'organization', about: 'Compare a provider usage export with what was recorded, per day and model.', shared: '/account/reconciliation', local: '/account/reconciliation' },
  dictionary: { label: 'Dictionary', icon: 'DI', scope: 'workspace', about: 'The data dictionary of a workspace (opens in the workspace).', shared: '/settings/dictionary', plain: '/settings/dictionary' },
  identity: { label: 'Identity', icon: 'ID', scope: 'organization', about: 'Single sign-on with your identity provider.', shared: '/account/identity', local: '/account/identity' },
  integrations: { label: 'Integrations', icon: 'IN', scope: 'organization', about: 'Send alerts and telemetry to the tools you already use.', shared: '/account/integrations', local: '/account/integrations' },
  'model-connections': { label: 'Model connections', icon: 'MC', scope: 'workspace', about: 'The models used for the agent, judging, compression and classification: which one is in force, what it may see, what it costs.', shared: '/account/models', local: '/account/models' },
  connectors: { label: 'Data connectors', icon: 'CN', scope: 'organization', about: 'Inbound mirrors: data sources the platform reads from.', shared: '/account/connectors', local: '/account/connectors' },
  gateways: { label: 'Gateways', icon: 'GW', scope: 'instance', about: 'The governed tool and agent gateways.', shared: '/account/gateways', local: '/account/gateways' },
  agents: { label: 'Agents (organization)', icon: 'AG', scope: 'organization', about: 'Registered agents and the A2A gateway.', shared: '/account/agents' },
  tools: { label: 'Tools (organization)', icon: 'TL', scope: 'organization', about: 'The tool directory, who may call which tool, tool policy.', shared: '/account/tools' },
  extensions: { label: 'Extensions', icon: 'EX', scope: 'instance', about: 'Install, review, enable and remove extensions: packs and connectors built by anyone.', shared: '/account/extensions', local: '/account/extensions' },
  // Workspace configuration pages (they were the Build sidebar group). `navKey` = the dashboard page key they stand for (role views, search and
  // breadcrumbs name them by it); the URLs are the pages' own. /connect and the rest redirect into the remembered workspace in shared mode.
  'workspace-clients': { label: 'Connect an agent', icon: 'CA', scope: 'workspace', navKey: 'connect', about: 'Connect a client (Claude Code, an SDK, a script) to the proxy: sources, routing and the playground.', shared: '/connect', local: '/connect' },   // a tab alias of the Observe row 'Connect an agent'
  'workspace-applications': { label: 'Applications', icon: 'AP', scope: 'workspace', navKey: 'applications', about: 'The applications that call the proxy: who owns them, their policy and their runs.', shared: '/connect/applications', local: '/connect/applications', plain: '/connect/applications' },
  'workspace-agents': { label: 'Agents', icon: 'AG', scope: 'workspace', navKey: 'agents', about: 'The agents of this workspace.', shared: '/agents', local: '/agents' },
  'workspace-projects': { label: 'Projects', icon: 'PJ', scope: 'workspace', navKey: 'projects', about: 'The projects of this workspace.', shared: '/projects', local: '/projects' },
  capabilities: { label: 'CapMesh registry', icon: 'CM', scope: 'organization', about: 'What the connected CapMesh registry syncs in: capabilities, their status and which applications use them.', shared: '/account/capabilities' },
}

/** The mode of the Admin console for a catalog context: 'shared', 'local' (workspace shell) or 'plain' (the R1 app). */
export const adminModeOf = (ctx) => (ctx && ctx.mode === 'shared' ? 'shared' : ctx && ctx.mode === 'local' && ctx.workspace_ui === true ? 'local' : 'plain')

const rowOf = (k, mode) => { const p = ADMIN_PAGES[k]; return { key: k, to: p[mode], label: p.label, icon: p.icon, scope: SCOPES[p.scope], title: `${p.about} Scope: ${SCOPES[p.scope]}.` } }
const tabOwner = (mode) => {
  const m = new Map()
  for (const set of ADMIN_TAB_SETS) if (ADMIN_PAGES[set.host][mode] && (!set.modes || set.modes.includes(mode))) for (const k of set.members) if (k !== set.host && ADMIN_PAGES[k][mode]) m.set(k, set)
  return m
}

/** The sidebar row of a page: a tab-set host is labelled by the set and carries its members as `tabs` (in-page tabs, not rows). */
function sidebarRow(k, mode) {
  const row = rowOf(k, mode)
  const set = ADMIN_TAB_SETS.find(x => x.host === k && (!x.modes || x.modes.includes(mode)))
  if (!set) return row
  const tabs = set.members.filter(m => ADMIN_PAGES[m][mode]).map(m => ({ key: m, label: ADMIN_PAGES[m].label, to: ADMIN_PAGES[m][mode], ...(ADMIN_PAGES[m].navKey ? { navKey: ADMIN_PAGES[m].navKey } : {}) }))
  return { ...row, label: set.label, title: `${set.about} Scope: ${SCOPES[ADMIN_PAGES[k].scope]}.`, tabs }
}

/** Sidebar sections of the Admin console for a mode, in group order; a group with no page in that mode is dropped. A page that is a tab of a
 *  set (ADMIN_TAB_SETS) has no row of its own: its set's row carries it in `tabs`. */
export function adminSections(mode) {
  const folded = tabOwner(mode)
  return ADMIN_GROUPS.map(g => ({
    section: g.label, id: g.id, collapsible: g.id !== 'start', remember: g.id !== 'start',
    ...(g.home && ADMIN_PAGES[g.home][mode] ? { to: ADMIN_PAGES[g.home][mode] } : {}),
    items: g.pages.filter(k => ADMIN_PAGES[k][mode] && !folded.has(k) && !ADMIN_OFF_NAV.includes(k)).map(k => sidebarRow(k, mode)),
  })).filter(s => s.items.length)
}

/** The rows of the pages that have no sidebar row (ADMIN_OFF_NAV) in a mode: the breadcrumbs and the page search still name them. */
export const adminOffNavRows = (mode) => ADMIN_OFF_NAV.filter(k => ADMIN_PAGES[k][mode]).map(k => rowOf(k, mode))

/** Every row of a console nav including the in-page tabs of its rows (the guide, the page search and the console home list them). */
export const withTabs = (sections) => (sections || []).map(s => ({ ...s, items: (s.items || []).flatMap(i => [i, ...(i.tabs || []).map(t => ({
  key: t.key, to: t.to, label: t.label, icon: (ADMIN_PAGES[t.key] || {}).icon, scope: SCOPES[(ADMIN_PAGES[t.key] || {}).scope], tabOf: i.key, ...(t.navKey ? { navKey: t.navKey } : {}) }))]) }))

// The instance Settings pages (they were tabs of the Settings page): in a plain install they are the Admin area; Settings itself and Audit are not.
const ADMIN_SETTINGS = ['/settings/configuration', '/settings/evaluation', '/settings/incident-detector', '/settings/telemetry', '/settings/privacy', '/settings/dictionary']
export const isAdminSettingsPath = (path) => ADMIN_SETTINGS.some(b => path === b || String(path).startsWith(`${b}/`))

const setAbout = (key) => { const set = ADMIN_TAB_SETS.find(x => x.host === key); return set ? set.about : '' }

/** The console home: the nav it is given (already filtered by mode and role), grouped, as [{id, label, about, rows: [{label, to, scope, about}]}]. */
export function adminOverview(sections) {
  return (sections || []).map(s => {
    const g = ADMIN_GROUPS.find(x => x.label === s.section) || null
    return {
      id: g ? g.id : String(s.section || '').toLowerCase().replace(/[^a-z0-9]+/g, '-'), label: s.section, about: g ? g.about : '',
      rows: (s.items || []).filter(i => !i.hidden).map(i => {
        const p = i.key ? ADMIN_PAGES[i.key] : null
        return { label: i.label, to: i.to, scope: i.scope || (p ? SCOPES[p.scope] : ''), about: setAbout(i.key) || (p ? p.about : ''), tabs: (i.tabs || []).map(t => ({ label: t.label, to: t.to })) }
      }),
    }
  }).filter(g => g.rows.length)
}

/** The console rows of a mode for the page search: [{key, label, to, scope}]. */
export const adminSearchRows = (mode) => [...withTabs(adminSections(mode)).flatMap(s => s.items).filter(i => !i.navKey), ...adminOffNavRows(mode)].map(i => ({ key: i.key, label: i.label, to: i.to, scope: i.scope }))

/** Every path a console page has in any mode (the page search drops the old page-name entries for them when it lists the console rows). */
export const ADMIN_PATHS = new Set(Object.values(ADMIN_PAGES).filter(p => !p.navKey).flatMap(p => [p.shared, p.local, p.plain].filter(Boolean)))

// The WORKSPACE section of the Admin area (scope-aware navigation): the settings of the workspace you are in. A workspace admin sees only this
// section; an organization admin sees it above the console groups; members and viewers see no Admin entry. Pure navigation data: the URLs are
// the existing /w/<ws>/settings/<tab> pages and the server decides every read and write as before. `tab` null = the settings home (General).
// Labels name their scope so they never repeat an organization page ("Tokens", "Catalogs").
export const WORKSPACE_SECTION = {
  label: 'Workspace',
  about: 'Settings of the workspace you are in: general, members, catalogs, tokens, evaluation.',
  pages: [
    { tab: null, label: 'General' },
    { tab: 'members', label: 'Members' },
    { tab: 'catalogs', label: 'Workspace catalogs' },
    { tab: 'tokens', label: 'Workspace tokens' },
    { tab: 'evaluation', label: 'Workspace evaluation' },
  ],
}

/** Who gets an Admin entry in a workspace shell: 'console' (organization admin: Workspace section + console groups), 'workspace' (workspace admin:
 *  the Workspace section only) or 'none' (members, viewers: no Admin entry). `wsAdmin` null = no workspace shell (a plain local install keeps its rows). */
/** Where a console page opens in a mode (a mode without its own path falls back to the plain /settings one): the Instance settings tab strip's hrefs. */
export const adminPath = (key, mode) => ADMIN_PAGES[key][mode] || ADMIN_PAGES[key].plain

/** The paths of the in-page tabs of the workspace settings page, for a settings home `to` (/w/<ws>/settings or /settings): the one sidebar row
 *  "Workspace settings" opens the home and owns these. */
export const workspaceTabPaths = (settingsTo) => WORKSPACE_SECTION.pages.filter(p => p.tab).map(p => `${String(settingsTo).replace(/\/+$/, '')}/${p.tab}`)

export const adminEntryFor = ({ orgAdmin = false, wsAdmin = null } = {}) => (wsAdmin === null || wsAdmin === undefined ? 'legacy' : orgAdmin ? 'console' : wsAdmin ? 'workspace' : 'none')
