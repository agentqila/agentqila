import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { ADMIN_GROUPS, ADMIN_PAGES, SCOPES, adminSearchRows, adminSections, adminModeOf, isAdminSettingsPath, adminOverview } from './navLayout.js'
import { accountNav, accountNavFor, NAV, areaFor, legacyRedirect, searchPages } from '../shell.js'

const shared = { mode: 'shared', role: 'admin', org_wide: true, workspace_ui: true }
const localWs = { mode: 'local', role: 'admin', org_wide: true, workspace_ui: true }
const localPlain = { mode: 'local', role: 'admin', org_wide: true, workspace_ui: false }

test('the Admin console groups are tasks, in this order, and every page sits in exactly one', () => {
  assert.deepEqual(ADMIN_GROUPS.map(g => g.label), ['', 'People and access', 'Organization', 'Connections', 'Directories and policy', 'Platform settings', 'Security, data and compliance'])   // the setup order (admin_flow.rs; ds/adminOrder.test.js), 2026-12-13
  const placed = ADMIN_GROUPS.flatMap(g => g.pages)
  assert.equal(new Set(placed).size, placed.length, 'a page is under two groups')
  assert.deepEqual([...placed].sort(), Object.keys(ADMIN_PAGES).sort())
  const labels = placed.map(k => ADMIN_PAGES[k].label)
  assert.equal(new Set(labels).size, labels.length, 'two admin pages share a label')
  for (const k of placed) {
    const p = ADMIN_PAGES[k]
    assert.ok(p.label && p.icon && p.about, k)
    assert.ok(SCOPES[p.scope], `${k}: unknown scope ${p.scope}`)
    assert.ok(p.shared || p.local || p.plain, `${k} is in no mode`)
  }
  for (const g of ADMIN_GROUPS) assert.ok(g.about, g.id)
})

test('shared admin: 30 rows in Get started + 6 groups of 6/4/4/3/6/6 (every group 3 to 7; the 7 Instance settings pages are ONE row with tabs), each URL once, nothing outside the console is claimed', () => {
  assert.deepEqual(accountNav.map(s => [s.section, s.items.length]), [['', 1], ['People and access', 6], ['Organization', 4], ['Connections', 4], ['Directories and policy', 3], ['Platform settings', 6], ['Security, data and compliance', 6]])
  for (const s of accountNav.slice(1)) assert.ok(s.items.length >= (s.section === 'Organization' ? 2 : 3) && s.items.length <= 7, `${s.section}: ${s.items.length} rows`)
  assert.deepEqual(accountNav[2].items.map(i => i.label), ['Setup', 'Departments', 'Workspaces', 'Catalog settings'], 'the tree has no row: the Organization heading opens it (section.to); Cost and budgets and Control tower are tree tabs, not rows')
  assert.equal(accountNav[2].to, '/account/organization')
  assert.deepEqual(accountNav[4].items.map(i => i.label), ['Agents (organization)', 'Tools (organization)', 'CapMesh registry'])
  const tos = accountNav.flatMap(s => s.items.map(i => i.to))
  assert.equal(tos.length, 30)
  assert.equal(new Set(tos).size, 30)
  for (const p of ['/account/cost', '/account/monitor']) assert.ok(!tos.includes(p), `${p} has no sidebar row`)
  assert.ok(adminSearchRows('shared').some(r => r.to === '/account/cost') && adminSearchRows('shared').some(r => r.to === '/account/monitor'), 'the page search still finds both')
  assert.deepEqual(accountNav[0].items.map(i => i.label), ['Get started'], 'Get started is one row above every group, with no heading')
  assert.equal(accountNav[0].collapsible, false)
  assert.ok(accountNav.slice(1).every(s => s.collapsible === true && s.remember === true))
  assert.deepEqual(accountNav[1].items.map(i => i.label), ['Identity', 'Users', 'Groups', 'Roles', 'Tokens', 'Access reviews'])
  assert.deepEqual(accountNav[5].items.map(i => i.label), ['Deployment setup', 'Incident detector', 'Instance settings', 'Features', 'Extensions', 'Debug setup'])
  // the old URLs of the Account console are all still rows
  for (const p of ['users', 'groups', 'roles', 'tokens', 'departments', 'workspaces', 'catalogs', 'settings', 'features', 'access-reviews', 'compliance-frameworks', 'agentic-posture', 'audit',
    'data-plane', 'reconciliation', 'identity', 'connectors', 'gateways', 'agents', 'tools', 'capabilities', 'models']) assert.ok(tos.includes(`/account/${p}`), p)   // models: Model connections (E16), added 2026-11-23
  // the Instance settings pages are tabs of ONE sidebar row (their page draws the tab strip): the row opens Configuration, the others are its tabs at the routes of the console
  assert.ok(tos.includes('/account/incident-detector'))
  const inst = accountNav.flatMap(s => s.items).find(i => i.key === 'configuration')
  assert.deepEqual(inst.tabs.map(t => t.to), ['/account/configuration', '/account/telemetry', '/account/telemetry/schema', '/account/telemetry/me', '/account/privacy', '/account/evaluation', '/account/privacy/custody'])
  for (const p of ['evaluation', 'privacy', 'privacy/custody', 'telemetry', 'telemetry/schema', 'telemetry/me']) assert.ok(!tos.includes(`/account/${p}`), `${p} is a tab, not a sidebar row`)
  assert.ok(tos.includes('/debug/setup'), 'Debug setup (moved here from the Debug menu; the page keeps its URL)')
  for (const i of accountNav.flatMap(s => s.items)) assert.ok(i.icon && i.scope && i.title, i.to)
})

test('local with workspaces: the same groups; shared-only pages and the page the Workspace settings row owns are not listed; settings pages keep their /settings URLs', () => {
  const s = accountNavFor(localWs)
  assert.deepEqual(s.map(x => [x.section, x.items.length]), [['', 1], ['People and access', 6], ['Organization', 3], ['Connections', 4], ['Platform settings', 6], ['Security, data and compliance', 5]])
  const tos = s.flatMap(x => x.items.map(i => i.to))
  assert.equal(new Set(tos).size, tos.length)
  for (const p of ['/settings/configuration', '/settings/incident-detector', '/debug/setup']) assert.ok(tos.includes(p), p)
  const inst = s.flatMap(x => x.items).find(i => i.key === 'configuration')
  assert.deepEqual(inst.tabs.map(t => t.to), ['/settings/configuration', '/settings/telemetry', '/settings/telemetry/schema', '/settings/telemetry/me', '/settings/privacy', '/settings/evaluation', '/settings/privacy/custody'])
  for (const p of ['/account/tools', '/account/capabilities', '/account/agents', '/account/settings', '/account/monitor', '/control-tower', '/settings', '/settings/dictionary']) assert.ok(!tos.includes(p), p)
  assert.deepEqual(accountNavFor({ ...localWs, role: 'viewer' }), [])
})

test('local plain (R1): one console with the R1 pages and the instance settings pages; Overview stays the console home', () => {
  const s = NAV.admin
  assert.deepEqual(s.map(x => [x.section, x.items.map(i => i.label)]), [
    ['People and access', ['Users', 'Grants']],
    ['Connections', ['Applications']],   // the dissolved Build group: a plain install has no Workspaces page, so Applications is a plain row; Connect an agent is an Observe row
    ['Directories and policy', ['Namespaces', 'Budgets']],
    ['Platform settings', ['Incident detector', 'Instance settings', 'Debug setup']],
    ['Security, data and compliance', ['Admin activity', 'Dictionary']]])   // the dissolved Build group: a plain install has no Workspaces page, so Applications is a plain row; Connect an agent is an Observe row
  assert.equal(s[1].items[0].to, '/connect/applications')
  assert.deepEqual(s[0].items.map(i => i.to), ['/admin/users', '/admin/grants'])
  assert.equal(s[4].items[0].to, '/admin/audit')
  assert.equal(adminModeOf(shared), 'shared'); assert.equal(adminModeOf(localWs), 'local'); assert.equal(adminModeOf(localPlain), 'plain'); assert.equal(adminModeOf(null), 'plain')
})

test('areaFor: the instance settings pages are in the Admin area of a plain install; Settings and Audit stay in the Dashboard', () => {
  for (const p of ['/settings/configuration', '/settings/evaluation', '/settings/incident-detector', '/settings/telemetry', '/settings/telemetry/schema', '/settings/telemetry/me', '/settings/privacy', '/settings/privacy/custody', '/settings/dictionary']) {
    assert.equal(areaFor(p), 'admin', p); assert.ok(isAdminSettingsPath(p), p)
  }
  for (const p of ['/settings', '/settings/audit', '/settings/audit/changes']) { assert.equal(areaFor(p), 'dashboard', p); assert.ok(!isAdminSettingsPath(p), p) }
})

test('shared mode: the old /settings/<instance page> URLs open the console page (they were dead); /settings itself stays the workspace page', () => {
  const o = { mode: 'shared', remembered: 'ws_a', workspaces: ['ws_a'] }
  assert.equal(legacyRedirect('/settings/configuration', '', '', o), '/account/configuration')
  assert.equal(legacyRedirect('/settings/privacy/custody', '?x=1', '#h', o), '/account/privacy/custody?x=1#h')
  assert.equal(legacyRedirect('/settings/telemetry/schema', '', '', o), '/account/telemetry/schema')
  assert.equal(legacyRedirect('/settings/evaluation', '', '', o), '/account/evaluation')
  assert.equal(legacyRedirect('/settings/incident-detector', '', '', o), '/account/incident-detector')
  assert.equal(legacyRedirect('/settings', '', '', o), '/w/ws_a/settings')
  assert.equal(legacyRedirect('/settings/audit', '', '', o), '/w/ws_a/settings/audit')
  assert.equal(legacyRedirect('/settings/dictionary', '', '', o), '/w/ws_a/settings/dictionary')
  assert.equal(legacyRedirect('/settings/configuration', '', '', { mode: 'local' }), null)
})

test('the console home lists every row of the nav it is given, grouped, with its scope and what it does', () => {
  const h = adminOverview(accountNav)
  assert.deepEqual(h.map(g => g.label), ADMIN_GROUPS.map(g => g.label))
  assert.equal(h.flatMap(g => g.rows).length, 30)
  const cfg = h.flatMap(g => g.rows).find(r => r.label === 'Instance settings')
  assert.equal(cfg.scope, 'Instance'); assert.ok(cfg.about.length > 10); assert.equal(cfg.to, '/account/configuration')
  assert.equal(cfg.tabs.length, 7, 'the home still lists every tab of the set')
  // a delegated administrator's nav (one row) lists one row, never a row their sidebar hides
  assert.deepEqual(adminOverview([{ section: 'Organization', items: accountNav[2].items.filter(i => i.to === '/account/departments')}]).flatMap(g => g.rows.map(r => r.label)), ['Departments'])
})

test('search: an admin finds the console pages by name; nobody else does; the old pages keep their names', () => {
  const find = (q, o) => searchPages(q, { limit: 30, ...o }).filter(r => r.label === q)
  assert.equal(find('Content privacy', { isAdmin: true, adminMode: 'shared' })[0].path, '/account/privacy')
  assert.equal(find('Tokens', { isAdmin: true, adminMode: 'shared' })[0].sub, 'Admin console')
  assert.equal(find('Content privacy', { isAdmin: true, adminMode: 'local' })[0].path, '/settings/privacy')
  assert.equal(find('Tokens', { isAdmin: false, adminMode: 'shared' }).length, 0)
  assert.equal(find('Tokens', { isAdmin: true }).length, 0, 'no mode, no admin rows (plain callers unchanged)')
})

test('App.jsx serves every console row: a route in the Admin area for each /account page, the local /settings pages, the home; old URLs keep working', () => {
  const APP = readFileSync(new URL('../App.jsx', import.meta.url), 'utf8')
  const area = APP.slice(APP.indexOf('function AccountArea('), APP.indexOf('function LegacyToWorkspace'))
  assert.match(area, /<Route path="home" element=\{<Navigate to="\/account\/organization" replace \/>\} \/>/, 'the old console home (no row) opens the organization tree')
  assert.match(area, /<Route index element=\{<Navigate to="\/account\/organization" replace \/>\} \/>/, 'the console opens on the organization tree')
  for (const p of Object.values(ADMIN_PAGES)) {
    if (p.shared && p.shared.startsWith('/account/')) assert.ok(area.includes(`path="${p.shared.slice('/account/'.length)}"`), `no /account route for ${p.shared}`)
    // a local install keeps the /settings URL (its LOCAL_PAGES route) and the /account twin redirects to it
    if (p.local && p.local.startsWith('/settings/') && p.shared) {
      assert.ok(APP.includes(`['${p.local}', <`), `${p.local} is not a local page`)
      assert.ok(area.includes(`<Navigate to="${p.local}" replace />`), `${p.shared} does not redirect to ${p.local} on a local install`)
    }
  }
  // the old Account console URLs still exist
  for (const r of ['workspaces', 'departments', 'users', 'roles', 'access-reviews', 'groups', 'catalogs', 'tokens', 'identity', 'connectors', 'gateways', 'data-plane', 'tools', 'capabilities', 'features', 'agents', 'cost', 'settings', 'audit', 'monitor']) assert.ok(area.includes(`path="${r}"`), r)
  // the area tab says Admin and opens the first admin page directly (ds/adminHome: /account/organization), with /account as the default argument
  assert.match(APP, /id: 'account', label: 'Admin console', to: adminTo/)
  assert.match(APP, /adminTo = '\/account'/)
  assert.match(APP, /adminHomeTo\(accountNavFor\(ctx, roleView\)\)/)
})
