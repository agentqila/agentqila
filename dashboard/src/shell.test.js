import test from 'node:test'
import assert from 'node:assert/strict'
import { AREAS, NAV, NAV_LEGACY, CONSOLIDATED_NAV, workspaceNavLegacy, PAGE_NAMES, accountNav, areaFor, areasFor, breadcrumbs, homeRedirect, legacyRedirect, navFor, nodePath,
  keepsR1App, parseWsPath, searchPages, switchTarget, wsViewKey, isCurrentWorkspaceAnswer, workspaceNav, workspaceNavFor, wsPath, carvedOut, rowIsExact } from './shell.js'

// Every fixed-path route of App.jsx before the shell (they keep their URLs and live in the Dashboard area).
const EXISTING = ['/', '/runs', '/guard', '/traces', '/quality', '/evaluation', '/compression', '/reliability', '/security', '/budget', '/ab-tests', '/playground',
  '/datasets', '/debugger', '/ab-compare', '/dictionary', '/lineage', '/compliance', '/context-analytics', '/analytics',
  '/agent-run', '/handoffs', '/trace', '/classic/context-analytics', '/classic/agent-run', '/classic/handoffs',
  '/classic/trace', '/finsecops', '/settings']

test('every existing route stays in the Dashboard area and has a page name', () => {
  for (const p of EXISTING) {
    assert.equal(areaFor(p), 'dashboard', p)
    assert.ok(PAGE_NAMES[p], p)
  }
  assert.equal(areaFor('/runs/9b1d'), 'dashboard')
  assert.equal(areaFor('/span/abc'), 'dashboard')
})

test('the new areas own their prefixes only', () => {
  assert.equal(areaFor('/context-catalog'), 'dashboard')   // Browse is a row of the Dashboard sidebar now (group Context catalog); the strip has no Catalog tab
  assert.equal(areaFor('/context-catalog/ns_ab12'), 'dashboard')
  assert.equal(areaFor('/admin/grants'), 'admin')
  assert.equal(areaFor('/catalogue'), 'dashboard')
  assert.equal(areaFor('/administrator'), 'dashboard')
})

test('breadcrumbs run from the area to the page, and a catalog node path replaces the page', () => {
  assert.deepEqual(breadcrumbs('/'), [{ label: 'Dashboard', to: '/' }, { label: 'Overview', to: '/' }])
  assert.deepEqual(breadcrumbs('/runs/9b1d').map(c => c.label), ['Dashboard', 'Runs', 'Run'])
  assert.deepEqual(breadcrumbs('/admin/users').map(c => c.label), ['Admin', 'Users'])
  const path = [{ id: 'org_default', name: 'Organization' }, { id: 'cat_f', name: 'Finance' }, { id: 'ns_p', name: 'Payroll' }]
  // big to small, once each: the catalog's own root is the organization, which leads (it is not repeated after Context catalog)
  assert.deepEqual(breadcrumbs('/context-catalog/ns_p', path), [
    { label: 'Organization', to: '/account' }, { label: 'Context catalog', to: '/context-catalog' },
    { label: 'Finance', to: '/context-catalog/cat_f' }, { label: 'Payroll', to: '/context-catalog/ns_p' }])
  assert.deepEqual(breadcrumbs('/context-catalog/ns_p').map(c => c.label), ['Context catalog', 'Browse'])
})

test('Admin is offered to admins only', () => {
  assert.deepEqual(areasFor({ role: 'admin' }).map(a => a.id), ['dashboard', 'admin'])
  assert.deepEqual(areasFor({ role: 'operator' }).map(a => a.id), ['dashboard'])
  assert.deepEqual(areasFor(null).map(a => a.id), ['dashboard'])
  assert.equal(AREAS.length, 3)
})

test('org-wide pages are disabled with a reason only in shared mode without org-level read', () => {
  const flat = ctx => navFor('dashboard', ctx, NAV_LEGACY).flatMap(s => s.items) // the sidebar before step 9; the new one is asserted below
  assert.ok(flat({ mode: 'local', org_wide: true }).every(i => !i.disabled))
  assert.ok(flat({ mode: 'shared', org_wide: true }).every(i => !i.disabled))
  const limited = flat({ mode: 'shared', org_wide: false })
  assert.deepEqual(limited.filter(i => !i.disabled).map(i => i.to), ['/runs', '/debug/setup', '/approvals'])  // the setup page is documentation plus a state read: any signed-in user; Approvals shows only what the server allows per scope, so an approver with a namespace grant can open it
  assert.equal(limited.find(i => i.to === '/').reason, 'Organization-wide view: ask an admin')
  assert.deepEqual(navFor('nope', {}), [])
})

test('search finds pages and catalog nodes, hides admin pages from others, and caps the list', () => {
  const nodes = [{ id: 'ns_p', name: 'Payroll', kind: 'namespace' }, { id: 'cat_f', name: 'Finance', kind: 'catalog' }]
  assert.deepEqual(searchPages('pay', { nodes }).map(r => r.path), ['/context-catalog/ns_p'])
  assert.deepEqual(searchPages('grants').map(r => r.path), [])
  assert.deepEqual(searchPages('grants', { isAdmin: true }).map(r => r.path), ['/admin/grants'])
  assert.equal(searchPages('a', { isAdmin: true, limit: 5 }).length, 5)
  assert.deepEqual(searchPages('   '), [])
})

test('a node path runs from the organization to the node', () => {
  const nodes = [{ id: 'org_default', name: 'Organization', parent: null }, { id: 'cat_f', name: 'Finance', parent: 'org_default' },
    { id: 'ns_p', name: 'Payroll', parent: 'cat_f' }]
  assert.deepEqual(nodePath('ns_p', nodes), [{ id: 'org_default', name: 'Organization' }, { id: 'cat_f', name: 'Finance' },
    { id: 'ns_p', name: 'Payroll' }])
  assert.deepEqual(nodePath('ns_x', nodes), [])
  assert.deepEqual(nodePath('ns_p', null), [])
})

test('a shared-mode user without org-wide view lands on Runs instead of the org-wide Overview', () => {
  assert.equal(homeRedirect({ mode: 'shared', org_wide: false }, '/'), '/runs')
  assert.equal(homeRedirect({ mode: 'shared', org_wide: true }, '/'), null)
  assert.equal(homeRedirect({ mode: 'local', org_wide: true }, '/'), null)
  assert.equal(homeRedirect({ mode: 'shared', org_wide: false }, '/runs'), null)
  assert.equal(homeRedirect(null, '/'), null)
})

test('workspace paths are built and parsed', () => {
  assert.equal(wsPath('ws_fin', '/runs'), '/w/ws_fin/runs')
  assert.equal(wsPath('ws_fin', 'runs/r1'), '/w/ws_fin/runs/r1')
  assert.equal(wsPath('ws_fin', '/'), '/w/ws_fin')
  assert.equal(wsPath('ws_fin'), '/w/ws_fin')
  assert.deepEqual(parseWsPath('/w/ws_fin'), { ws: 'ws_fin', tail: '/' })
  assert.deepEqual(parseWsPath('/w/ws_fin/'), { ws: 'ws_fin', tail: '/' })
  assert.deepEqual(parseWsPath('/w/ws_fin/runs/r1'), { ws: 'ws_fin', tail: '/runs/r1' })
  assert.equal(parseWsPath('/w/'), null)
  assert.equal(parseWsPath('/w'), null)
  assert.equal(parseWsPath('/runs'), null)
  assert.equal(parseWsPath('/wx/ws_fin'), null)
  assert.equal(parseWsPath(undefined), null)
  for (const p of ['/', '/runs', '/context-catalog/ns_p', '/settings/tokens']) {
    assert.deepEqual(parseWsPath(wsPath('ws_a', p)), { ws: 'ws_a', tail: p })
  }
})

test('local mode: unprefixed URLs render as today; /w/ws_default/<p> goes to /<p>; other workspaces are not redirected', () => {
  const local = { mode: 'local' }
  for (const p of [...EXISTING, '/runs/9b1d', '/context-catalog', '/context-catalog/ns_p', '/admin/users']) {
    assert.equal(legacyRedirect(p, '', '', local), null, p)
  }
  assert.equal(legacyRedirect('/w/ws_default/runs', '?q=1', '#t', local), '/runs?q=1#t')
  assert.equal(legacyRedirect('/w/ws_default', '', '', local), '/')
  assert.equal(legacyRedirect('/w/ws_default/runs/9b1d', '', '', local), '/runs/9b1d')
  assert.equal(legacyRedirect('/w/ws_default/context-catalog/ns_p', '', '', local), '/context-catalog/ns_p')
  assert.equal(legacyRedirect('/w/ws_fin/runs', '', '', local), null, 'renders "Workspace not found"')
})

test('shared mode: unprefixed URLs move into the remembered or first workspace, keeping query and hash', () => {
  const workspaces = [{ id: 'ws_default', name: 'Default' }, { id: 'ws_fin', name: 'Finance' }]
  const shared = { mode: 'shared', remembered: 'ws_fin', workspaces }
  assert.equal(legacyRedirect('/runs', '?status=failed', '#top', shared), '/w/ws_fin/runs?status=failed#top')
  assert.equal(legacyRedirect('/', '', '', shared), '/w/ws_fin')
  assert.equal(legacyRedirect('/runs/9b1d', '', '', shared), '/w/ws_fin/runs/9b1d')
  assert.equal(legacyRedirect('/guard', '', '', shared), '/w/ws_fin/guard')
  assert.equal(legacyRedirect('/context-catalog', '', '', shared), '/w/ws_fin/context-catalog')
  assert.equal(legacyRedirect('/context-catalog/ns_p', '', '', shared), '/w/ws_fin/context-catalog/ns_p')
  for (const p of EXISTING) assert.ok(legacyRedirect(p, '', '', shared).startsWith('/w/ws_fin'), p)
  // The remembered workspace is no longer mine: the first one.
  assert.equal(legacyRedirect('/runs', '', '', { ...shared, remembered: 'ws_gone' }), '/w/ws_default/runs')
  assert.equal(legacyRedirect('/runs', '', '', { mode: 'shared', workspaces: ['ws_x'] }), '/w/ws_x/runs')
  // No workspace: no redirect (the page shows the empty state).
  assert.equal(legacyRedirect('/runs', '', '', { mode: 'shared', remembered: 'ws_fin', workspaces: [] }), null)
  // Already in a workspace, the Account console, R1 admin pages and sign-in stay where they are.
  for (const p of ['/w/ws_fin/runs', '/account', '/account/users', '/admin', '/admin/grants', '/login']) {
    assert.equal(legacyRedirect(p, '', '', shared), null, p)
  }
  assert.equal(legacyRedirect('/catalogue', '', '', shared), '/w/ws_fin/catalogue', 'only /context-catalog itself maps to explore')
  for (const p of ['/w', '/w/', '/w//']) assert.equal(legacyRedirect(p, '?a=1', '', shared), '/w/ws_fin?a=1', p)
})

test('switching workspace keeps the page, except a run page, which goes to the Runs list', () => {
  assert.equal(switchTarget('/w/ws_a/guard', 'ws_b'), '/w/ws_b/guard')
  assert.equal(switchTarget('/w/ws_a', 'ws_b'), '/w/ws_b')
  assert.equal(switchTarget('/w/ws_a/settings/tokens', 'ws_b'), '/w/ws_b/settings/tokens')
  assert.equal(switchTarget('/w/ws_a/runs/9b1d', 'ws_b'), '/w/ws_b/runs')
  assert.equal(switchTarget('/w/ws_a/runs', 'ws_b'), '/w/ws_b/runs')
  assert.equal(switchTarget('/w/ws_a/tools', 'ws_b'), '/w/ws_b/tools')
  // Local mode has no Tools page: no item in its navigation and no entry in the page search.
  for (const area of Object.keys(NAV)) {
    assert.ok(!NAV[area].flatMap(x => x.items).some(i => i.to.endsWith('/tools')), area)
  }
  assert.ok(!searchPages('tools', { isAdmin: true }).some(r => r.path.endsWith('/tools') && r.path !== '/guard/tools')) // /guard/tools is the Tool decisions tab
  assert.equal(switchTarget('/account/users', 'ws_b'), '/w/ws_b')
  assert.equal(switchTarget('/runs/9b1d', 'ws_b'), '/w/ws_b/runs')
  assert.equal(switchTarget('/guard', 'ws_b'), '/w/ws_b/guard')
})

test('the workspace (legacy) and Account console navigations', () => {
  const items = workspaceNavLegacy('ws_fin').flatMap(s => s.items)
  assert.deepEqual(items.map(i => [i.to, i.label]), [['/w/ws_fin', 'Overview'], ['/w/ws_fin/runs', 'Runs'],
    ['/w/ws_fin/guard', 'Guard'], ['/w/ws_fin/anomalies', 'Anomalies'], ['/w/ws_fin/incidents', 'Incidents'], ['/w/ws_fin/evaluation', 'Evaluation'], ['/w/ws_fin/compression', 'Compression'], ['/w/ws_fin/reliability', 'Reliability'], ['/w/ws_fin/insights', 'Insights'], ['/w/ws_fin/security', 'Security'], ['/w/ws_fin/finsecops', 'FinSecOps'], ['/w/ws_fin/connect', 'Connect an agent'], ['/w/ws_fin/playground', 'Playground'], ['/w/ws_fin/context-catalog', 'Browse'],
    ['/w/ws_fin/tools', 'Tools'], ['/w/ws_fin/agents', 'Agents'], ['/w/ws_fin/projects', 'Projects'], ['/w/ws_fin/settings', 'Settings']])
  // every page stays listed (same urls, same labels), each in exactly one group
  const flatAcct = accountNav.flatMap(s => s.items).map(i => [i.to, i.label])
  assert.deepEqual([...flatAcct].sort(), [
    ['/account/departments', 'Departments'], ['/account/workspaces', 'Workspaces'], ['/account/users', 'Users'], ['/account/roles', 'Roles'],
    ['/account/access-reviews', 'Access reviews'], ['/account/groups', 'Groups'], ['/account/catalogs', 'Catalog settings'], ['/account/tools', 'Tools (organization)'],
    ['/account/capabilities', 'CapMesh registry'], ['/account/agents', 'Agents (organization)'], 
    ['/account/tokens', 'Tokens'], ['/account/identity', 'Identity'], ['/account/integrations', 'Integrations'], ['/account/connectors', 'Data connectors'], ['/account/gateways', 'Gateways'], ['/account/get-started', 'Get started'],
    ['/account/data-plane', 'Data plane'], ['/account/reconciliation', 'Reconciliation'], ['/account/features', 'Features'], ['/account/extensions', 'Extensions'], ['/account/compliance-frameworks', 'Compliance frameworks'], ['/account/agentic-posture', 'Agentic security posture'], ['/account/models', 'Model connections'], ['/account/settings', 'Setup'], ['/account/audit', 'Organization audit'],
    // the instance Settings pages: ONE row (Instance settings, opening Configuration); Evaluation settings, Content privacy, Re-identification and the three telemetry pages are its tabs (item.tabs)
    ['/account/configuration', 'Instance settings'],
    ['/account/setup', 'Deployment setup'], ['/account/incident-detector', 'Incident detector'], ['/debug/setup', 'Debug setup'], ['/settings/dictionary', 'Dictionary']].sort())
  assert.equal(new Set(flatAcct.map(r => r[0])).size, flatAcct.length)
  for (const i of [...items, ...accountNav.flatMap(s => s.items)]) assert.ok(i.icon, i.to)
  // six collapsible task groups of 3-7 rows, in the setup order (admin_flow.rs, ds/adminOrder.test.js) (the Admin console, ds/adminLayout.js), remembered per viewer; one page, one group
  assert.deepEqual(accountNav.map(s => [s.section, s.items.length]), [['', 1], ['People and access', 6], ['Organization', 4], ['Connections', 4], ['Directories and policy', 3], ['Platform settings', 6], ['Security, data and compliance', 6]])
  assert.ok(accountNav.slice(1).every(s => s.collapsible === true && s.remember === true) && accountNav[0].collapsible === false)
  assert.deepEqual(accountNav[2].items.map(i => i.label), ['Setup', 'Departments', 'Workspaces', 'Catalog settings'])
  assert.deepEqual(accountNav[4].items.map(i => i.label), ['Agents (organization)', 'Tools (organization)', 'CapMesh registry'])
  assert.deepEqual(accountNav[3].items.map(i => i.label), ['Model connections', 'Data connectors', 'Integrations', 'Gateways'])
  assert.deepEqual(accountNav[1].items.map(i => i.label), ['Identity', 'Users', 'Groups', 'Roles', 'Tokens', 'Access reviews'])
})

test('breadcrumbs follow the real hierarchy: Organization > Department > Workspace, Organization > Catalog > Namespace', () => {
  const ws = { workspaceName: 'Finance', shared: true }
  assert.deepEqual(breadcrumbs('/w/ws_fin/runs', null, { ...ws, departmentName: 'Treasury' }), [
    { label: 'Organization', to: '/account' }, { label: 'Treasury', to: '/account/departments' },
    { label: 'Finance', to: '/w/ws_fin' }, { label: 'Runs', to: '/w/ws_fin/runs' }])
  assert.deepEqual(breadcrumbs('/w/ws_fin', null, ws).map(c => c.label), ['Organization', 'Finance', 'Overview'], 'department unknown')
  assert.deepEqual(breadcrumbs('/w/ws_fin', null, { workspaceName: 'Finance', departmentName: 'Treasury' }).map(c => c.label),
    ['Treasury', 'Finance', 'Overview'], 'not shared: no organization above, but its department is named')
  assert.deepEqual(breadcrumbs('/account/catalogs').map(c => c.label), ['Organization', 'Catalog settings'])
  assert.deepEqual(breadcrumbs('/account/catalogs/cat_f/permissions', null, { detailName: 'Finance' }).map(c => c.label),
    ['Organization', 'Catalog settings', 'Finance', 'Permissions'])
  assert.deepEqual(breadcrumbs('/account/catalogs/cat_f/schemas/ns_p', null, { detailName: 'Finance', childName: 'Payroll' }), [
    { label: 'Organization', to: '/account' }, { label: 'Catalog settings', to: '/account/catalogs' },
    { label: 'Finance', to: '/account/catalogs/cat_f' }, { label: 'Payroll', to: '/account/catalogs/cat_f/schemas/ns_p' }])
  assert.deepEqual(breadcrumbs('/account/catalogs/cat_f/schemas/ns_p').map(c => c.label), ['Organization', 'Catalog settings', 'cat_f', 'ns_p'])
})

test('breadcrumbs inside a workspace start at the workspace; in the Account console at Organization', () => {
  const ws = { workspaceName: 'Finance' }
  assert.deepEqual(breadcrumbs('/w/ws_fin/runs', null, ws), [{ label: 'Finance', to: '/w/ws_fin' }, { label: 'Runs', to: '/w/ws_fin/runs' }])
  assert.deepEqual(breadcrumbs('/w/ws_fin', null, ws).map(c => c.label), ['Finance', 'Overview'])
  assert.deepEqual(breadcrumbs('/w/ws_fin/runs/9b1d', null, ws), [{ label: 'Finance', to: '/w/ws_fin' },
    { label: 'Runs', to: '/w/ws_fin/runs' }, { label: 'Run', to: '/w/ws_fin/runs/9b1d' }])
  assert.deepEqual(breadcrumbs('/w/ws_fin/settings/tokens', null, ws), [{ label: 'Finance', to: '/w/ws_fin' },
    { label: 'Workspace settings', to: '/w/ws_fin/settings' }, { label: 'Tokens', to: '/w/ws_fin/settings/tokens' }])
  assert.deepEqual(breadcrumbs('/w/ws_fin/context-catalog', null, ws).map(c => c.label), ['Finance', 'Context catalog'])
  const path = [{ id: 'cat_f', name: 'Finance' }, { id: 'ns_p', name: 'Payroll' }]
  assert.deepEqual(breadcrumbs('/w/ws_fin/context-catalog/ns_p', path, ws), [{ label: 'Organization', to: '/account' }, { label: 'Finance', to: '/w/ws_fin' },
    { label: 'Context catalog', to: '/w/ws_fin/context-catalog' }, { label: 'Finance', to: '/w/ws_fin/context-catalog/cat_f' },
    { label: 'Payroll', to: '/w/ws_fin/context-catalog/ns_p' }])
  assert.deepEqual(breadcrumbs('/w/ws_fin/guard').map(c => c.label), ['ws_fin', 'Safety'], 'no name yet: the id')

  assert.deepEqual(breadcrumbs('/account/workspaces'), [{ label: 'Organization', to: '/account' },
    { label: 'Workspaces', to: '/account/workspaces' }])
  assert.deepEqual(breadcrumbs('/account/workspaces/ws_fin/members', null, { detailName: 'Finance' }), [
    { label: 'Organization', to: '/account' }, { label: 'Workspaces', to: '/account/workspaces' },
    { label: 'Finance', to: '/account/workspaces/ws_fin' }, { label: 'Members', to: '/account/workspaces/ws_fin/members' }])
  assert.deepEqual(breadcrumbs('/account/groups/grp_0123456789abcdef').map(c => c.label),
    ['Organization', 'Groups', 'grp_0123456789abcdef'])
  assert.deepEqual(breadcrumbs('/account').map(c => c.label), ['Organization'])
  // Tools: the workspace page and the Account console tabs.
  assert.deepEqual(breadcrumbs('/w/ws_fin/tools', null, ws), [{ label: 'Finance', to: '/w/ws_fin' },
    { label: 'Tools (workspace)', to: '/w/ws_fin/tools' }])
  assert.deepEqual(breadcrumbs('/account/tools'), [{ label: 'Organization', to: '/account' },
    { label: 'Tools (organization)', to: '/account/tools' }])
  assert.deepEqual(breadcrumbs('/account/tools/policy', null, { detailName: 'ignored' }), [
    { label: 'Organization', to: '/account' }, { label: 'Tools (organization)', to: '/account/tools' },
    { label: 'Policy', to: '/account/tools/policy' }])
  assert.deepEqual(breadcrumbs('/account/tools/registry').map(c => c.label), ['Organization', 'Tools (organization)', 'Tool directory'])
  assert.deepEqual(breadcrumbs('/account/tools/access').map(c => c.label), ['Organization', 'Tools (organization)', 'Access'])
  assert.deepEqual(breadcrumbs('/account/agents/a2a').map(c => c.label), ['Organization', 'Agents (organization)', 'A2A gateway'])
  assert.deepEqual(breadcrumbs('/w/ws_fin/agents', null, ws), [{ label: 'Finance', to: '/w/ws_fin' },
    { label: 'Agents (workspace)', to: '/w/ws_fin/agents' }])
  assert.deepEqual(breadcrumbs('/w/ws_fin/projects', null, ws), [{ label: 'Finance', to: '/w/ws_fin' },
    { label: 'Projects', to: '/w/ws_fin/projects' }])
  // Cost: the console tabs and a workspace's cost detail with its tabs.
  assert.deepEqual(breadcrumbs('/account/cost'), [{ label: 'Organization', to: '/account' },
    { label: 'Cost and budgets', to: '/account/cost' }])
  assert.deepEqual(breadcrumbs('/account/cost/budgets').map(c => c.label), ['Organization', 'Cost and budgets', 'Budgets'])
  assert.deepEqual(breadcrumbs('/account/cost/settings').map(c => c.label), ['Organization', 'Cost and budgets', 'Settings'])
  assert.deepEqual(breadcrumbs('/account/cost/reconciliation').map(c => c.label), ['Organization', 'Cost and budgets', 'Reconciliation'])
  assert.deepEqual(breadcrumbs('/account/gateways').map(c => c.label), ['Organization', 'Gateways'])
  assert.deepEqual(breadcrumbs('/account/cost/w/ws_fin', null, { detailName: 'Finance' }), [
    { label: 'Organization', to: '/account' }, { label: 'Cost and budgets', to: '/account/cost' },
    { label: 'Finance', to: '/account/cost/w/ws_fin' }])
  assert.deepEqual(breadcrumbs('/account/cost/w/ws_fin/models', null, { detailName: 'Finance' }), [
    { label: 'Organization', to: '/account' }, { label: 'Cost and budgets', to: '/account/cost' },
    { label: 'Finance', to: '/account/cost/w/ws_fin' }, { label: 'Models', to: '/account/cost/w/ws_fin/models' }])
  assert.deepEqual(breadcrumbs('/account/cost/w/ws_fin/principals').map(c => c.label),
    ['Organization', 'Cost and budgets', 'ws_fin', 'Principals'], 'no name yet: the id')
  assert.deepEqual(breadcrumbs('/account/cost/w/ws_fin/daily').map(c => c.label), ['Organization', 'Cost and budgets', 'ws_fin', 'Daily'])
  assert.deepEqual(breadcrumbs('/account/cost/w').map(c => c.label), ['Organization', 'Cost and budgets'])
  // Unprefixed paths keep the R1 crumbs.
  assert.deepEqual(breadcrumbs('/runs/9b1d').map(c => c.label), ['Dashboard', 'Runs', 'Run'])
})

test('keepsR1App: only a server without workspaces (404, 503, network) keeps the R1 app', () => {
  assert.equal(keepsR1App(new TypeError('Failed to fetch')), true)
  assert.equal(keepsR1App({ status: 404 }), true)
  assert.equal(keepsR1App({ status: 503 }), true)
  for (const status of [400, 401, 403, 500, 502]) assert.equal(keepsR1App({ status }), false, String(status))
})

test('explorer crumbs: an asset ends the path, a tab segment is not a crumb, the id is', () => {
  const path = [{ id: 'org_default', name: 'Organization', kind: 'org' }, { id: 'cat_f', name: 'Finance', kind: 'catalog' },
    { id: 'ns_p', name: 'payments', kind: 'namespace' }, { id: 'asset_0123456789abcdef', name: 'refund_payment', kind: 'asset' }]
  const local = [{ label: 'Organization', to: '/account' }, { label: 'Context catalog', to: '/context-catalog' },
    { label: 'Finance', to: '/context-catalog/cat_f' }, { label: 'payments', to: '/context-catalog/ns_p' },
    { label: 'refund_payment', to: '/context-catalog/asset_0123456789abcdef' }]
  assert.deepEqual(breadcrumbs('/context-catalog/asset_0123456789abcdef', path), local)
  assert.deepEqual(breadcrumbs('/context-catalog/asset_0123456789abcdef/permissions', path), local)
  assert.deepEqual(breadcrumbs('/context-catalog/ns_p/overview', path.slice(0, 3)).map(c => c.to),
    ['/account', '/context-catalog', '/context-catalog/cat_f', '/context-catalog/ns_p'])
  assert.deepEqual(breadcrumbs('/context-catalog/ns_p/overview').map(c => c.label), ['Context catalog', 'Browse'], 'no path yet')
  const ws = { workspaceName: 'Finance WS' }
  assert.deepEqual(breadcrumbs('/w/ws_fin/context-catalog/asset_0123456789abcdef/usage', path.slice(1), ws), [
    { label: 'Organization', to: '/account' }, { label: 'Finance WS', to: '/w/ws_fin' }, { label: 'Context catalog', to: '/w/ws_fin/context-catalog' },
    { label: 'Finance', to: '/w/ws_fin/context-catalog/cat_f' }, { label: 'payments', to: '/w/ws_fin/context-catalog/ns_p' },
    { label: 'refund_payment', to: '/w/ws_fin/context-catalog/asset_0123456789abcdef' }])
  assert.deepEqual(breadcrumbs('/w/ws_fin/context-catalog/cat_f/permissions', path.slice(1, 2), ws).map(c => c.label),
    ['Organization', 'Finance WS', 'Context catalog', 'Finance'])
  // Malformed path entries are skipped; a nameless one shows its id.
  assert.deepEqual(breadcrumbs('/context-catalog/ns_p', [null, { name: 'no id' }, { id: 'ns_p' }]).map(c => c.label),
    ['Organization', 'Context catalog', 'ns_p'])
  assert.deepEqual(breadcrumbs('/context-catalog/ns_p', [null]).map(c => c.label), ['Context catalog', 'Browse'])
})

// The owner's case: a department's workspace, an asset whose catalog trail starts at the Organization root. The two paths were glued as
// "Department General > Workspace Claude Code > Context catalog > Organization > <asset>": the organization appeared after the catalog.
test('catalog asset inside a workspace: Organization > Department > Workspace > Context catalog > path > asset, each level once', () => {
  const trail = [{ id: 'org_default', name: 'Organization', kind: 'org' }, { id: 'cat_1', name: 'Agents', kind: 'catalog' },
    { id: 'ns_cc', name: 'claude_code', kind: 'namespace' }, { id: 'asset_e88f7e9c', name: 'Claude Code e88f7e9c', kind: 'asset' }]
  const opts = { workspaceName: 'Claude Code', departmentName: 'General' }
  const local = breadcrumbs('/w/ws_cc/context-catalog/asset_e88f7e9c', trail, opts).map(c => c.label)
  assert.deepEqual(local, ['Organization', 'General', 'Claude Code', 'Context catalog', 'Agents', 'claude_code', 'Claude Code e88f7e9c'])
  const shared = breadcrumbs('/w/ws_cc/context-catalog/asset_e88f7e9c', trail, { ...opts, shared: true }).map(c => c.label)
  assert.deepEqual(shared, ['Organization', 'General', 'Claude Code', 'Context catalog', 'Agents', 'claude_code', 'Claude Code e88f7e9c'])
  for (const list of [local, shared]) assert.equal(list.filter(l => /^organization$/i.test(l)).length, 1, 'Organization once, first')
  // a named organization leads with its name and the catalog's root is still not repeated
  const named = breadcrumbs('/w/ws_cc/context-catalog/asset_e88f7e9c', trail, { ...opts, shared: true, organizationName: 'Acme' }).map(c => c.label)
  assert.equal(named[0], 'ORGANIZATION Acme')
  assert.equal(named.filter(l => /organization/i.test(l)).length, 1)
  // outside a workspace: Organization > Context catalog > path
  assert.deepEqual(breadcrumbs('/context-catalog/asset_e88f7e9c', trail).map(c => c.label), ['Organization', 'Context catalog', 'Agents', 'claude_code', 'Claude Code e88f7e9c'])
})

test('redirects keep the id (node or asset) and the tab segment both ways', () => {
  const local = { mode: 'local' }
  const shared = { mode: 'shared', remembered: 'ws_fin', workspaces: [{ id: 'ws_fin' }] }
  for (const tail of ['/ns_p/overview', '/cat_f/permissions', '/asset_0123456789abcdef', '/asset_0123456789abcdef/usage']) {
    for (const old of ['/catalog', '/data-catalog']) assert.equal(legacyRedirect(`${old}${tail}`, '?k=tool', '', shared), `/w/ws_fin/context-catalog${tail}?k=tool`, tail)
    assert.equal(legacyRedirect(`/context-catalog${tail}`, '?k=tool', '', shared), `/w/ws_fin/context-catalog${tail}?k=tool`, tail)
    assert.equal(legacyRedirect(`/w/ws_fin/explore${tail}`, '', '#x', shared), `/w/ws_fin/context-catalog${tail}#x`, tail)
    for (const old of ['/w/ws_default/explore', '/w/ws_default/catalog', '/w/ws_default/context-catalog']) assert.equal(legacyRedirect(`${old}${tail}`, '', '#x', local), `/context-catalog${tail}#x`, tail)
    for (const old of ['/catalog', '/data-catalog']) assert.equal(legacyRedirect(`${old}${tail}`, '?a=1', '', local), `/context-catalog${tail}?a=1`, tail)
    assert.equal(legacyRedirect(`/context-catalog${tail}`, '', '', local), null, tail)
    assert.equal(legacyRedirect(`/w/ws_fin/context-catalog${tail}`, '', '', shared), null, tail)
  }
  assert.equal(legacyRedirect('/w/ws_default/context-catalog', '', '', local), '/context-catalog')
})

test('page search maps node results to the workspace explorer when given a workspace', () => {
  const nodes = [{ id: 'ns_p', name: 'Payroll', kind: 'namespace' }, { id: 'cat_f', name: 'Payments', kind: 'catalog' },
    { name: 'Pay no id', kind: 'catalog' }, null]
  assert.deepEqual(searchPages('pay', { nodes }).map(r => r.path), ['/context-catalog/ns_p', '/context-catalog/cat_f'])
  assert.deepEqual(searchPages('pay', { nodes, ws: 'ws_fin' }).map(r => [r.path, r.type, r.icon]), [
    ['/w/ws_fin/context-catalog/ns_p', 'namespace', 'NS'], ['/w/ws_fin/context-catalog/cat_f', 'catalog', 'CT']])
  assert.deepEqual(searchPages('pay', { nodes: 'junk' }), [])
})

test('the Debug page is one Govern row, always shown, open to every signed-in user', () => {
  const item = navFor('dashboard', { mode: 'local' }).flatMap(s => s.items).find(i => i.to === '/debug')
  assert.ok(item && !item.debugOnly && !item.orgWide && !item.child, 'Debug is a top-level Govern row (its Setup page is also an Admin console row)')
  assert.equal(item.toWhenOff, '/debug/setup')
  assert.equal(PAGE_NAMES['/debug'], 'Debug'); assert.equal(areaFor('/debug'), 'dashboard')
})

test('Security, encryption and privacy, and FinSecOps are in the Governance group (and Security, FinSecOps in the workspace nav)', () => {
  const gov = NAV_LEGACY.dashboard.find(s => s.section === 'Governance').items
  for (const [to, label] of [['/security', 'Security'], ['/settings/privacy', 'Encryption and privacy'], ['/finsecops', 'FinSecOps'], ['/compliance', 'Compliance'], ['/alerts', 'Alerts']]) {
    assert.ok(gov.some(i => i.to === to && i.label === label && i.icon), to)
  }
  const ws = workspaceNavLegacy('ws_fin').flatMap(s => s.items).map(i => i.to)
  assert.ok(ws.includes('/w/ws_fin/security') && ws.includes('/w/ws_fin/finsecops'))
})

test('Topology is in the Monitoring group and has a page name', () => {
  const monitoring = NAV_LEGACY.dashboard.find(s => s.section === 'Monitoring')
  assert.ok(monitoring.items.some(i => i.to === '/topology' && i.label === 'Topology'))
  assert.equal(PAGE_NAMES['/topology'], 'Topology')
  assert.equal(PAGE_NAMES['/runs/heatmap'], 'Heatmap')
})

test('every nav item that has a page-name entry is reachable, Agent analytics included, and no item carries a permanent n/a badge', () => {
  const items = NAV_LEGACY.dashboard.flatMap(s => s.items)
  assert.ok(items.some(i => i.to === '/analytics' && i.label === 'Agent analytics'), '/analytics has an inbound link')
  assert.deepEqual(items.filter(i => i.badgeNoData), [], 'a badge that can never show data is not drawn')
})

test('Tool decisions and Attachments are dashboard pages with a name, a nav entry and a why note', async () => {
  const { pageWhy } = await import('./ds/pageWhy.js')
  for (const p of ['/tool-decisions', '/attachments']) {
    assert.equal(areaFor(p), 'dashboard', p)
    assert.ok(PAGE_NAMES[p], p)
    assert.ok(NAV_LEGACY.dashboard.flatMap(s => s.items).some(i => i.to === p), p)
    assert.ok(pageWhy(p) && pageWhy(p).why && pageWhy(p).when, p)
  }
})

test('the routed subtree is keyed by workspace and epoch, and a late answer of another workspace is dropped', () => {
  assert.notEqual(wsViewKey('ws_a', 3), wsViewKey('ws_b', 3))
  assert.notEqual(wsViewKey('ws_a', 3), wsViewKey('ws_a', 4))
  assert.equal(wsViewKey('ws_a', 3), wsViewKey('ws_a', 3))
  assert.equal(isCurrentWorkspaceAnswer('ws_a', 'ws_a'), true)
  assert.equal(isCurrentWorkspaceAnswer('ws_a', 'ws_b'), false)
  assert.equal(isCurrentWorkspaceAnswer(null, 'ws_b'), true)  // local mode: no workspace to compare
})

test('Debug setup is always in the Monitoring nav (not debug-only, not org-wide), named, explained and routed', async () => {
  const mon = NAV_LEGACY.dashboard.find(s => s.section === 'Monitoring').items
  const item = mon.find(i => i.to === '/debug/setup')
  assert.ok(item && item.label === 'Debug setup')
  assert.ok(!item.debugOnly && !item.orgWide && !item.disabled, 'visible with debug off, and to every signed-in user')
  assert.equal(PAGE_NAMES['/debug/setup'], 'Debug setup'); assert.equal(areaFor('/debug/setup'), 'dashboard')
  assert.deepEqual(breadcrumbs('/debug/setup').map(c => c.label), ['Dashboard', 'Debug', 'Debug setup']) // a tab of the Debug page now
  const { pageWhy } = await import('./ds/pageWhy.js')
  assert.ok(pageWhy('/debug/setup').why && pageWhy('/w/ws_a/debug/setup'))
  const lim = navFor('dashboard', { mode: 'shared', org_wide: false }, NAV_LEGACY).flatMap(s => s.items).find(i => i.to === '/debug/setup')
  assert.ok(lim && !lim.disabled, 'a shared-mode user without org-wide view still reaches it')
  assert.ok(searchPages('debug setup', {}).some(p => p.path === '/debug/setup'))
})

test('tabs of the merged Incidents, Debug and Quality pages name their page in the crumbs, in a workspace too, and Ctrl+K finds them', () => {
  assert.deepEqual(breadcrumbs('/incidents/feed').map(c => c.label), ['Dashboard', 'Incidents', 'Anomaly feed'])
  assert.deepEqual(breadcrumbs('/w/ws_a/incidents/agent').map(c => c.label), ['ws_a', 'Incidents', 'Flagged agent'])
  assert.deepEqual(breadcrumbs('/quality/checks').map(c => c.label), ['Dashboard', 'Quality', 'Checks'])
  assert.deepEqual(breadcrumbs('/offline-eval/runs').map(c => c.label), ['Dashboard', 'Offline evaluation', 'Compare evaluated runs'])
  assert.deepEqual(breadcrumbs('/w/ws_a/offline-eval/datasets').map(c => c.label), ['ws_a', 'Offline evaluation', 'Datasets'])
  assert.ok(searchPages('offline evaluation', {}).some(p => p.path === '/offline-eval'), 'Ctrl+K finds the Offline evaluation page')
  assert.ok(searchPages('safety probes', {}).some(p => p.path === '/offline-eval/probes'), 'Ctrl+K finds an offline tab')
  assert.deepEqual(breadcrumbs('/debug/step').map(c => c.label), ['Dashboard', 'Debug', 'Step through'])
  assert.deepEqual(breadcrumbs('/incidents').map(c => c.label), ['Dashboard', 'Incidents'])
  for (const old of ['/anomalies', '/rogue', '/debugger', '/evaluation', '/reliability', '/ab-tests', '/ab-compare', '/datasets']) {
    assert.ok(PAGE_NAMES[old], `${old} stays named (Ctrl+K)`)
  }
})

// ---- the consolidated navigation (page-consolidation step 9) ----
const flatNav = (ctx, nav = NAV) => navFor('dashboard', ctx, nav).flatMap(s => s.items)
const permanent = (items) => items.filter(i => !i.child) // the 8 top-level entries; sub-rows are tested apart

test('the local sidebar lists the pages in five purpose groups (Observe / Evaluate / Govern / Context catalog / Admin), each page once, with its canonical label', () => {
  assert.equal(CONSOLIDATED_NAV, true)
  const items = flatNav({ mode: 'local' })
  assert.deepEqual(navFor('dashboard', { mode: 'local' }).map(s => [s.section, s.items.map(i => [i.to, i.label])]), [
    ['Observe', [['/', 'Overview'], ['/connect', 'Connect an agent'], ['/runs', 'Runs'], ['/incidents', 'Incidents']]],
    ['Evaluate', [['/quality', 'Quality'], ['/offline-eval', 'Offline evaluation']]],
    ['Govern', [['/guard', 'Safety'], ['/cost', 'Cost and savings'], ['/settings/audit', 'Audit'], ['/governance/coverage', 'Enforcement coverage'], ['/debug', 'Debug']]],   // declared (track G-D): Enforcement coverage is one Govern row
    ['Context catalog', [['/context-catalog', 'Browse'], ['/control-tower', 'Actions']]],
    ['Admin', [['/settings', 'Workspace settings']]],
  ])
  // no indented child rows any more (Applications was one): the Build group is dissolved; Compare runs is a Runs tab, so it has no row
  assert.deepEqual(items.filter(i => i.child).map(i => i.label), [])
  assert.ok(!items.some(i => ['/connect/applications'].includes(i.to)), 'Applications is a tab of the Admin Workspaces row')
  assert.ok(NAV.dashboard.every(s => s.collapsible && s.remember && s.defaultOpen), 'collapsible, remembered, open until folded')
  for (const i of items) assert.ok(i.icon, i.to)
})

test('the shared workspace sidebar: the same groups, the workspace configuration pages are no rows, the roll-up named Control tower', () => {
  const nav = workspaceNav('ws_fin')
  assert.deepEqual(nav.map(s => [s.section, s.items.map(i => i.label)]), [
    ['Observe', ['Overview', 'Connect an agent', 'Runs', 'Compare runs', 'Incidents']],
    ['Evaluate', ['Quality', 'Offline evaluation']],
    ['Govern', ['Safety', 'Cost and savings', 'Audit', 'Enforcement coverage', 'Debug']],   // declared (track G-D)
    ['Context catalog', ['Browse', 'Actions', 'Tools (workspace)']],   // Tools is folded into Browse (its tab) while Browse is shown, see foldRows
    ['Admin', ['Workspace settings']],
  ])
  assert.equal(nav[3].items[1].to, '/w/ws_fin/monitor')
  assert.equal(nav.flatMap(s => s.items).find(i => i.label === 'Debug').toWhenOff, '/w/ws_fin/debug/setup')
  assert.deepEqual(nav.flatMap(s => s.items).filter(i => i.child).map(i => i.label), ['Compare runs'])
  // a local install with workspaces: the local roll-up takes the same place
  const local = workspaceNavFor('ws_default', { mode: 'local', workspace_ui: true })
  assert.deepEqual(local[3].items.map(i => [i.label, i.to]).slice(0, 2), [['Browse', '/w/ws_default/context-catalog'], ['Actions', '/control-tower']])
  assert.deepEqual(local[2].items.map(i => [i.label, i.to]).slice(-1), [['Debug', '/w/ws_default/debug']])
  assert.deepEqual(local[4].items.map(i => [i.label, i.to]), [['Workspace settings', '/w/ws_default/settings']])
})

test('a carved-out row does not light up the page above it (Settings on Audit, Connect on Applications; Runs stays lit on Compare runs, its own tab); the Overview stays exact', () => {
  assert.equal(carvedOut('/runs', '/runs/compare'), false, 'Compare runs is a tab of Runs')
  assert.equal(carvedOut('/w/a/runs', '/w/a/runs/compare'), false)
  assert.equal(carvedOut('/runs', '/runs/abc123'), false)
  assert.equal(carvedOut('/settings', '/settings/audit/changes'), true)
  assert.equal(carvedOut('/settings', '/settings/privacy'), false)
  assert.equal(carvedOut('/connect', '/connect/applications'), true)
  assert.equal(carvedOut('/connect', '/connect/sources'), false)
  const all = workspaceNavFor('a', { mode: 'shared', org_wide: true, workspace_ui: true }).flatMap(s => s.items)
  assert.equal(rowIsExact(all, '/w/a/runs'), false, 'a run page still lights up Runs')
  assert.equal(rowIsExact(all, '/w/a'), true)
})

test('every entry opens a page (its path is a page name and an old alias is never an entry), and the old entries still resolve through aliases', async () => {
  const { resolveAlias, WIRED_ALIASES } = await import('./ds/routeAliases.js')
  for (const i of [...flatNav({ mode: 'local' }), ...workspaceNav('w').flatMap(s => s.items)]) {
    const path = i.to.replace(/^\/w\/w/, '') || '/'
    assert.ok(PAGE_NAMES[path] || ['/context-catalog', '/tools', '/agents', '/projects', '/monitor'].includes(path), path)
    assert.equal(resolveAlias(path, '', '', WIRED_ALIASES), null, `${path} is an alias, not a page`)
  }
  // every entry of the legacy sidebar still lands somewhere: a page itself or a wired alias
  for (const i of NAV_LEGACY.dashboard.flatMap(s => s.items)) {
    const [path] = i.to.split('#')
    assert.ok(PAGE_NAMES[path], path)
  }
})

test('a limited shared-mode principal: Runs, Safety (Approvals) and Debug stay enabled, the org-wide pages are disabled with the reason', () => {
  const items = flatNav({ mode: 'shared', org_wide: false })
  assert.deepEqual(items.filter(i => !i.disabled).map(i => i.to), ['/connect', '/runs', '/guard', '/governance/coverage', '/debug', '/context-catalog']) // Debug (its Setup tab) keeps a path for every principal; coverage (track G-D) is a workspace-scoled read, not org-wide
  assert.equal(items.find(i => i.to === '/cost').reason, 'Organization-wide view: ask an admin')
  assert.ok(flatNav({ mode: 'shared', org_wide: true }).every(i => !i.disabled))
})

test('flipping CONSOLIDATED_NAV is the whole rollback: the legacy arrays are intact and complete', () => {
  assert.equal(NAV_LEGACY.dashboard.flatMap(s => s.items).length, 30) // the plan's 29 plus the Debug row that shows only while debug mode is on
  assert.equal(workspaceNavLegacy('w').flatMap(s => s.items).length, 18)
})

test('E2: a delegated department Monitor link is an Account path with a route in App.jsx', async () => {
  const { departmentMonitorLinks } = await import('./ds/delegationsView.js')
  const fs = await import('node:fs')
  const [link] = departmentMonitorLinks({ department_admin: ['dep_1'], departments: [{ id: 'dep_1', name: 'Finance' }] })
  assert.ok(link.to.startsWith('/account/departments/'))  // under the Account area the delegated shell keeps
  const app = fs.readFileSync(new URL('./App.jsx', import.meta.url), 'utf8')
  assert.ok(app.includes('path="departments/:dep/monitor"'))
})

test('local mode: Control tower is in the local sidebar only', () => {
  const tos = ctx => navFor('dashboard', ctx).flatMap(s => s.items).map(i => i.to)
  assert.ok(tos({ mode: 'local' }).includes('/control-tower'))
  assert.ok(!tos({ mode: 'shared', org_wide: true }).includes('/control-tower'))
})

test('the Debug row opens Setup while debug mode is off and held requests while it is on; it is current on every Debug page', async () => {
  const { navTarget, navActive } = await import('./ds/sidebarNav.js')
  const row = flatNav({ mode: 'local' }).find(i => i.to === '/debug')
  assert.equal(navTarget(row, false), '/debug/setup'); assert.equal(navTarget(row, null), '/debug/setup'); assert.equal(navTarget(row, true), '/debug')
  const plain = flatNav({ mode: 'local' }).find(i => i.to === '/runs')
  assert.equal(navTarget(plain, false), '/runs'); assert.equal(navActive(plain, '/runs'), false)
  for (const p of ['/debug', '/debug/setup', '/debug/step']) assert.equal(navActive(row, p), true, p)
  assert.equal(navActive(row, '/debugger'), false); assert.equal(navActive(row, '/runs'), false)
  const ws = workspaceNav('ws_a').flatMap(s => s.items).find(i => i.label === 'Debug')
  assert.equal(navTarget(ws, false), '/w/ws_a/debug/setup'); assert.equal(navActive(ws, '/w/ws_a/debug/setup'), true)
})
