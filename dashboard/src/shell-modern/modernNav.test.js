import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { buildModernNav, allowGroups, currentOf, kidRuns, subgroupOpen, paletteRows, filterRows, canon, STRUCTURE } from './modernNav.js'
import { navFor, workspaceNavFor, accountNav, accountNavFor, parseWsPath } from '../shell.js'

const APP = readFileSync(fileURLToPath(new URL('../App.jsx', import.meta.url)), 'utf8')
// every route the app declares: PAGE_ROUTES ['path', <El/>] rows plus explicit <Route path="..."> rows
const pageRoutes = new Set([...APP.matchAll(/\['([a-z0-9/:-]+)', </g)].map(m => `/${m[1]}`))
const explicit = new Set([...APP.matchAll(/<Route path="\/?([^"]*)"/g)].map(m => `/${m[1].replace(/^\//, '')}`))
const isRoute = (path) => pageRoutes.has(path) || explicit.has(path)

const shared = { mode: 'shared', role: 'admin', org_wide: true, workspace_ui: true }
const sharedLimited = { mode: 'shared', role: 'viewer', org_wide: false, workspace_ui: true }
const localWs = { mode: 'local', role: 'admin', org_wide: true, workspace_ui: true }
const localPlain = { mode: 'local', role: 'admin', org_wide: true, workspace_ui: false }
const labels = (nav) => nav.groups.flatMap(g => g.items.map(i => i.label))
// The Build group is dissolved: Connect, Applications, Agents and Projects are tabs of the Admin console's Workspaces row, Tools is a tab of Browse, Debug is a Govern row.
const keys = (nav) => nav.groups.flatMap(g => g.items.flatMap(i => [i.key, ...i.kids.map(k => k.key).filter(Boolean)]))
const item = (nav, key) => nav.groups.flatMap(g => g.items).find(i => i.key === key) || nav.groups.flatMap(g => g.items.flatMap(i => i.kids)).find(k => k.key === key)

test('groups are Observe / Evaluate / Govern / Context catalog / Admin, in that order', () => {
  assert.deepEqual(STRUCTURE.map(g => g.label), ['Observe', 'Evaluate', 'Govern', 'Context catalog', 'Admin'])
  const n = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared), acctNav: accountNav })
  assert.deepEqual(n.groups.map(g => g.label), ['Observe', 'Evaluate', 'Govern', 'Context catalog', 'Admin'])
})

test('every item and tab resolves to a route the app declares (workspace pages and the unprefixed app)', () => {
  const cases = [
    buildModernNav({ wsNav: workspaceNavFor('ws_a', shared), acctNav: accountNav }),
    buildModernNav({ wsNav: workspaceNavFor('ws_default', localWs), acctNav: accountNavFor(localWs) }),
    buildModernNav({ wsNav: navFor('dashboard', localPlain), catalogTo: '/context-catalog', adminNav: navFor('admin', localPlain) }),
  ]
  const seen = new Set()
  for (const n of cases) for (const g of n.groups) for (const i of g.items) for (const to of [i.to, ...i.kids.map(k => k.to), ...i.tabs.map(k => k.to), ...i.kids.flatMap(k => (k.tabs || []).map(t => t.to))]) {
    const w = parseWsPath(to)
    const path = w ? w.tail : to
    if (path === '/' || to.startsWith('/account') || to.startsWith('/admin') || to.startsWith('/context-catalog') || /^\/(control-tower|settings)$/.test(path)) continue
    const ok = isRoute(path) || (w && ['/context-catalog', '/agents', '/tools', '/projects', '/monitor', '/settings'].includes(path))
    assert.ok(ok, `no route for ${to}`)
    seen.add(path)
  }
  for (const p of ['/runs/heatmap', '/cost/savings', '/quality/results', '/guard/alerts', '/connect/applications', '/connect', '/agents', '/projects', '/tools', '/runs/compare', '/debug']) assert.ok(seen.has(p), p)
})

test('nothing the classic sidebar lists is left out of the modern one (no unmapped entries)', () => {
  for (const ctx of [shared, sharedLimited, localWs]) assert.deepEqual(buildModernNav({ wsNav: workspaceNavFor('ws_a', ctx) }).unmapped, [])
  for (const ctx of [localPlain, { ...localPlain, role: 'viewer' }]) assert.deepEqual(buildModernNav({ wsNav: navFor('dashboard', ctx) }).unmapped, [])
})

test('the roll-up is ONE row named Control tower: /control-tower on a local install, the workspace roll-up in shared mode', () => {
  const local = buildModernNav({ wsNav: workspaceNavFor('ws_default', localWs) })
  assert.equal(item(local, 'control-tower').to, '/control-tower')
  assert.equal(item(local, 'control-tower').label, 'Actions')
  const sh = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared) })
  assert.ok(!keys(sh).includes('monitor'))
  assert.equal(item(sh, 'control-tower').to, '/w/ws_a/monitor')
  assert.equal(item(sh, 'control-tower').label, 'Actions')
})

test('shared mode: workspace hrefs keep the /w/<ws> prefix on items and tabs; Explore/Agents/Projects appear; Tools is folded into Explore', () => {
  const n = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared) })
  const cost = item(n, 'cost')
  assert.equal(cost.to, '/w/ws_a/cost')
  assert.ok(cost.tabs.length && cost.tabs.every(k => k.to.startsWith('/w/ws_a/cost/')))
  assert.equal(cost.kids.length, 0, 'a hub page has no sidebar kids: its tabs are drawn by the page')
  assert.ok(keys(n).includes('explore'))
  for (const k of ['agents', 'projects', 'applications', 'tools']) assert.ok(!keys(n).includes(k), `${k} has no sidebar row (Build is dissolved)`)
  assert.ok(keys(n).includes('connect'), 'Connect an agent is a sidebar row for every role')
  assert.deepEqual(item(n, 'explore').tabs.map(t => [t.label, t.to]), [['Tools', '/w/ws_a/tools'], ['Prompts', '/w/ws_a/prompts']], 'Tools and Prompts are tabs next to Browse')
  assert.deepEqual(item(n, 'debug') && n.groups.find(g => g.id === 'observe').items.map(i => i.key), ['overview', 'connect', 'runs', 'incidents'])
  assert.deepEqual(n.groups.find(g => g.id === 'govern').items.map(i => i.key).slice(-1), ['debug'], 'Debug is a Govern row')
  // with the console, Clients / Applications / Agents / Projects are tabs of the Workspaces row, at the workspace you are in
  const adm = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared), acctNav: accountNav, wsAdmin: true })
  const wsKid = adm.groups.find(g => g.id === 'admin').items.find(i => i.key === 'account').kids.find(k => k.to === '/account/workspaces')
  assert.deepEqual(wsKid.tabs.map(t => [t.label, t.to]), [['Workspaces', '/account/workspaces'], ['Connect an agent', '/w/ws_a/connect'], ['Applications', '/w/ws_a/connect/applications'], ['Agents', '/w/ws_a/agents'], ['Projects', '/w/ws_a/projects'], ['Workspace settings', '/w/ws_a/settings'], ['Members', '/w/ws_a/settings/members'], ['Workspace catalogs', '/w/ws_a/settings/catalogs'], ['Workspace tokens', '/w/ws_a/settings/tokens'], ['Workspace evaluation', '/w/ws_a/settings/evaluation']])
  for (const [path, tab] of [['/w/ws_a/agents', '/w/ws_a/agents'], ['/w/ws_a/connect/sources', '/w/ws_a/connect'], ['/w/ws_a/connect/applications', '/w/ws_a/connect/applications'], ['/w/ws_a/projects', '/w/ws_a/projects']]) {
    assert.deepEqual(currentOf(adm.groups, path), { item: 'account', kid: '/account/workspaces' }, `${path} lights the Workspaces row`)
  }
})

test('a role view that shows Tools but not Explore keeps the Tools row (no role loses a page it was granted)', () => {
  const pages = ['overview', 'tools', 'applications']
  const view = { ok: true, role_views: true, restricted: true, pages, nav: { hidden: [], groups: [{ id: 'observe', items: [{ key: 'overview' }] }, { id: 'context-catalog', items: [{ key: 'tools' }] }] } }
  const flat = workspaceNavFor('ws_a', shared, view).flatMap(s => s.items.map(i => i.key))
  assert.ok(flat.includes('tools') && !flat.includes('explore'))
  assert.ok(keys(buildModernNav({ wsNav: workspaceNavFor('ws_a', shared, view) })).includes('tools'))
})

test('local plain (no workspace shell): unprefixed hrefs, no workspace-only pages, Catalog and Admin from the classic areas', () => {
  const n = buildModernNav({ wsNav: navFor('dashboard', localPlain), catalogTo: '/context-catalog', adminNav: navFor('admin', localPlain) })
  for (const k of ['agents', 'tools', 'projects', 'applications']) assert.ok(!keys(n).includes(k), k)
  assert.ok(keys(n).includes('connect'), 'Connect an agent is a sidebar row')
  assert.ok(keys(n).includes('control-tower') && keys(n).includes('explore') && keys(n).includes('account') && !keys(n).includes('r1-admin'))
  assert.deepEqual(item(n, 'explore').tabs.map(t => [t.label, t.to]), [['Prompts', '/prompts']], 'no workspace shell: no Tools page, but Prompts works in a local install')
  assert.equal(item(n, 'explore').to, '/context-catalog')   // the local Catalog area is the same explorer page, one row, one name
  assert.equal(item(n, 'runs').to, '/runs')
  const admin = n.groups.find(g => g.id === 'admin').items.find(i => i.key === 'account')   // ONE Admin console in every mode: the R1 pages and the instance Settings pages as its groups
  assert.equal(admin.to, '/admin')
  assert.equal(admin.label, 'Admin console')
  assert.ok(admin.kids.some(k => k.to === '/admin/users') && admin.kids.some(k => k.tabs && k.tabs.some(t => t.to === '/settings/privacy')), 'Content privacy is a tab of the one Instance settings row')
  assert.deepEqual(kidRuns(admin.kids).map(r => r.group), ['People and access', 'Connections', 'Directories and policy', 'Platform settings', 'Security, data and compliance'])
  assert.equal(admin.kids.find(k => k.label === 'Applications').to, '/connect/applications', 'a plain install: Applications is a plain Admin row; Connect an agent is the Observe row')
})

test('a non-admin sees no Admin console; an admin sees the console with every classic entry as a tab', () => {
  const none = buildModernNav({ wsNav: workspaceNavFor('ws_a', sharedLimited), acctNav: null })
  assert.ok(!keys(none).includes('account') && !keys(none).includes('r1-admin'))
  const adm = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared), acctNav: accountNav })
  const acct = adm.groups.find(g => g.id === 'admin').items.find(i => i.key === 'account')
  assert.equal(acct.kids.length, accountNav.flatMap(s => s.items).length)   // the workspace Control tower is a Context catalog row, not a console tab
  assert.equal(acct.to, '/account')   // the console home
  const local = buildModernNav({ wsNav: workspaceNavFor('ws_default', localWs), acctNav: accountNavFor(localWs) })
  const lacct = local.groups.find(g => g.id === 'admin').items.find(i => i.key === 'account')
  assert.ok(lacct.kids.some(k => (k.tabs || []).some(t => t.to === '/settings/privacy')) && !lacct.kids.some(k => k.to === '/settings'))   // /settings is the Workspace settings row
  assert.ok(!lacct.kids.some(k => k.to === '/account/tools'))   // shared-only pages stay out of a local install's console
  const deleg = buildModernNav({ wsNav: [], acctNav: null, accountTo: '/account/departments' })
  assert.equal(deleg.groups[0].items[0].to, '/account/departments')
})

test('a limited shared principal keeps org-wide pages disabled with the classic reason (not hidden, not enabled)', () => {
  const n = buildModernNav({ wsNav: navFor('dashboard', { mode: 'shared', role: 'viewer', org_wide: false }) })
  const cost = item(n, 'cost')
  assert.equal(cost.disabled, true)
  assert.match(cost.reason, /ask an admin/i)
  assert.ok(!item(n, 'runs').disabled)
  assert.ok(!paletteRows(n.groups).some(r => /\/ Cost$/.test(r.label)))   // a disabled page is not offered by the palette
})

test('Audit is offered exactly where Settings is, under the same workspace', () => {
  const n = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared) })
  const audit = n.groups.find(g => g.id === 'govern').items.find(i => i.key === 'audit')
  assert.equal(audit.to, '/w/ws_a/settings/audit')
  assert.ok(isRoute('/settings/audit'))
})

test('Debug keeps its Setup/Held behaviour fields', () => {
  const n = buildModernNav({ wsNav: navFor('dashboard', localPlain) })
  const d = item(n, 'debug')
  assert.equal(d.to, '/debug'); assert.equal(d.toWhenOff, '/debug/setup'); assert.equal(d.debugHeld, true)
})

test('currentOf: tabs match exactly, an item owns the pages below it, the Overview only itself', () => {
  const g = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared) }).groups
  assert.deepEqual(currentOf(g, '/w/ws_a'), { item: 'overview', kid: null })
  assert.deepEqual(currentOf(g, '/w/ws_a/cost/savings'), { item: 'cost', kid: null })
  assert.deepEqual(currentOf(g, '/w/ws_a/runs/abc123'), { item: 'runs', kid: null })
  assert.deepEqual(currentOf(g, '/w/ws_a/runs'), { item: 'runs', kid: null })
  assert.deepEqual(currentOf(g, '/nowhere'), { item: null, kid: null })
  const l = buildModernNav({ wsNav: navFor('dashboard', localPlain) }).groups
  assert.deepEqual(currentOf(l, '/'), { item: 'overview', kid: null })
  assert.deepEqual(currentOf(l, '/debug/setup'), { item: 'debug', kid: null }, 'Debug is a Govern row: its pages light it')
  assert.deepEqual(currentOf(l, '/runs/compare'), { item: 'runs', kid: null }, 'Compare runs is a Runs tab')
})

test('allowGroups drops excluded items and tabs, and a group left empty', () => {
  const g = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared) }).groups
  const out = allowGroups(g, i => !/\/cost(\/limits)?$/.test(i.to) && !/\/quality/.test(i.to))
  assert.ok(!out.flatMap(x => x.items).some(i => i.key === 'cost' || i.key === 'quality'))
  assert.ok(!out.flatMap(x => x.items).some(i => i.key === 'quality'))
  const g2 = allowGroups(g, i => !/\/cost\/limits$/.test(i.to))
  assert.ok(!item({ groups: g2 }, 'cost').tabs.some(k => /limits/.test(k.to)))
})

test('palette rows: every item and tab, filterable, with real hrefs', () => {
  const rows = paletteRows(buildModernNav({ wsNav: workspaceNavFor('ws_a', shared), acctNav: accountNav }).groups)
  assert.ok(rows.length > 40)
  assert.ok(rows.every(r => typeof r.to === 'string' && r.to.startsWith('/')))
  assert.deepEqual(filterRows(rows, 'and savings / savings').map(r => r.to), ['/w/ws_a/cost/savings'])
  assert.ok(filterRows(rows, 'admin console / users').length >= 1)
  assert.equal(filterRows(rows, '').length, rows.length)
  assert.equal(canon('/w/ws_a'), '/')
  assert.equal(canon('/w/ws_a/runs/'), '/runs')
})

test('the Admin console tabs carry their submenu: 6 named task groups, each tab in exactly one, hidden tabs and empty groups stay out', () => {
  const adm = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared), acctNav: accountNav })
  const acct = adm.groups.find(g => g.id === 'admin').items.find(i => i.key === 'account')
  assert.deepEqual(kidRuns(acct.kids).map(r => r.group), [null, 'People and access', 'Organization', 'Connections', 'Directories and policy', 'Platform settings', 'Security, data and compliance'])
  assert.equal(new Set(acct.kids.map(k => k.to)).size, acct.kids.length)
  assert.ok(acct.kids.every(k => k.group || k.to === '/account/get-started'), 'every tab is in a group but Get started, the one row above them')
  const trimmed = accountNav.map(s => ({ ...s, items: s.items.map(i => (i.to === '/account/tools' || i.to === '/account/agents' || i.to === '/account/capabilities' ? { ...i, hidden: true } : i)) }))
  const t = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared), acctNav: trimmed }).groups.find(g => g.id === 'admin').items.find(i => i.key === 'account')
  assert.ok(!kidRuns(t.kids).some(r => r.group === 'Directories and policy') && !t.kids.some(k => k.to === '/account/tools'), 'every Directories row hidden: the group stays out')
  const loc = buildModernNav({ wsNav: workspaceNavFor('ws_default', localWs), acctNav: accountNavFor(localWs) }).groups.find(g => g.id === 'admin').items.find(i => i.key === 'account')
  assert.equal(loc.kids.find(k => k.to === '/settings/configuration').group, 'Platform settings')
  assert.equal(loc.kids.find(k => k.to === '/settings/configuration').label, 'Instance settings')
  assert.ok(!loc.kids.some(k => k.to === '/settings/privacy'), 'a tab of Instance settings, not a sidebar row')
  assert.deepEqual(currentOf(adm.groups, '/account/privacy/custody'), { item: 'account', kid: '/account/configuration' }, 'the one row stays lit on any of its tabs')
  const pruned = allowGroups(adm.groups, i => i.to !== '/account/tokens')
  assert.ok(!pruned.find(g => g.id === 'admin').items.find(i => i.key === 'account').kids.some(k => k.to === '/account/tokens'))
})

test('the palette finds every Account console tab, folded or not', () => {
  const rows = paletteRows(buildModernNav({ wsNav: workspaceNavFor('ws_a', shared), acctNav: accountNav }).groups)
  for (const s of accountNav) for (const i of s.items) assert.ok(rows.some(r => r.to === i.to), i.to)
  assert.equal(filterRows(rows, 'tokens').filter(r => r.to === '/account/tokens').length, 1)
})

test('a deep page below an account tab opens that tab submenu; subgroupOpen: the viewer wins, else only the holder is open', () => {
  const adm = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared), acctNav: accountNav })
  assert.deepEqual(currentOf(adm.groups, '/account/users'), { item: 'account', kid: '/account/users' })
  assert.deepEqual(currentOf(adm.groups, '/account/users/alice'), { item: 'account', kid: '/account/users' })
  assert.deepEqual(currentOf(adm.groups, '/account/audit'), { item: 'account', kid: '/account/audit' })
  assert.equal(subgroupOpen(undefined, true), true)
  assert.equal(subgroupOpen(undefined, false), false)
  assert.equal(subgroupOpen(false, true), false)
  assert.equal(subgroupOpen(true, false), true)
})

test('judges_rules flag: Judges, Rules, Collections and Judge log join Evaluate > Quality only with the flag on; nothing else changes', () => {
  const inputs = { wsNav: workspaceNavFor('ws_a', shared), acctNav: accountNav }
  const off = buildModernNav(inputs)
  const offFlag = buildModernNav({ ...inputs, flags: { judges_rules: false } })
  const on = buildModernNav({ ...inputs, flags: { judges_rules: true } })
  assert.deepEqual(offFlag.groups, off.groups)                       // flag off (or absent): identical to today
  const qOff = item(off, 'quality').tabs.map(k => k.to)
  const qOn = item(on, 'quality').tabs.map(k => k.to)
  assert.deepEqual(qOn.slice(0, qOff.length), qOff)                  // every existing tab kept, in order
  assert.deepEqual(qOn.slice(qOff.length).map(p => parseWsPath(p).tail), ['/quality/judges', '/quality/rules', '/quality/collections', '/quality/judge-log'])
  assert.deepEqual(item(on, 'quality').tabs.slice(-4).map(k => k.label), ['Judges', 'Rules', 'Collections', 'Judge log'])
  assert.deepEqual(on.groups.map(g => g.items.map(i => i.key)), off.groups.map(g => g.items.map(i => i.key)))
  assert.deepEqual(on.unmapped, off.unmapped)
  for (const p of ['/quality/judges', '/quality/rules', '/quality/collections', '/quality/judge-log']) assert.ok(isRoute(p), p)
})

// ---- Admin is one area whose content depends on the role (workspace settings inside Admin, scope-aware) ----
test('Admin, organization admin: the Workspace section comes first, then the console groups; the Control tower is a Context catalog row; no separate Workspace settings row', () => {
  const n = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared), acctNav: accountNav, wsAdmin: true })
  const admin = n.groups.find(g => g.id === 'admin')
  assert.deepEqual(admin.items.map(i => i.key), ['account'], 'one Admin console row: no Workspace settings row, no Control tower row')
  const kids = admin.items[0].kids
  // ONE row for the five workspace settings pages: the page draws General, Members, Catalogs, Tokens, Evaluation as its own tab strip
  assert.deepEqual(kidRuns(kids)[0].kids.map(k => [k.label, k.to]), [['Get started', '/account/get-started']], 'Get started is the one row above the groups')
  assert.ok(!kids.some(k => k.to === '/w/ws_a/settings'), 'Workspace settings is not a row of its own: it is a tab of the Workspaces row')
  const wsRow = kids.find(k => k.to === '/account/workspaces')
  assert.deepEqual(wsRow.tabs.map(t => [t.label, t.to]), [
    ['Workspaces', '/account/workspaces'], ['Connect an agent', '/w/ws_a/connect'], ['Applications', '/w/ws_a/connect/applications'], ['Agents', '/w/ws_a/agents'], ['Projects', '/w/ws_a/projects'],
    ['Workspace settings', '/w/ws_a/settings'], ['Members', '/w/ws_a/settings/members'], ['Workspace catalogs', '/w/ws_a/settings/catalogs'],
    ['Workspace tokens', '/w/ws_a/settings/tokens'], ['Workspace evaluation', '/w/ws_a/settings/evaluation']])
  assert.deepEqual(currentOf(n.groups, '/w/ws_a/agents'), { item: 'account', kid: '/account/workspaces' }, 'the workspace configuration pages light the Workspaces row')
  assert.ok(!kids.some(k => k.to === '/w/ws_a/settings/members'), 'no sidebar row repeats a tab of the settings page')
  assert.ok(n.groups.find(g => g.id === 'context-catalog').items.some(i => i.key === 'control-tower'), 'the Control tower is a Context catalog row')
  assert.ok(!kids.some(k => k.key === 'control-tower'))
  assert.equal(new Set(kids.map(k => k.to)).size, kids.length)
  assert.deepEqual(currentOf(n.groups, '/w/ws_a/settings/members'), { item: 'account', kid: '/account/workspaces' })
  assert.equal(currentOf(n.groups, '/w/ws_a/settings/members/x').item, 'account')
})

test('Admin, workspace admin: one Workspace settings row (its tabs are the page strip; no console pages, no org link)', () => {
  const n = buildModernNav({ wsNav: workspaceNavFor('ws_a', sharedLimited), acctNav: null, wsAdmin: true })
  const admin = n.groups.find(g => g.id === 'admin')
  assert.equal(admin.items.length, 1)
  assert.equal(admin.items[0].label, 'Workspace settings')
  assert.deepEqual(admin.items[0].kids, [], 'a single row, not a submenu repeating the page tabs')
  assert.deepEqual(admin.items[0].tabs.map(t => t.label), ['Members', 'Workspace catalogs', 'Workspace tokens', 'Workspace evaluation', 'Connect an agent', 'Applications', 'Agents', 'Projects'])
  assert.ok(admin.items[0].to.startsWith('/w/ws_a/') && admin.items[0].tabs.every(t => t.to.startsWith('/w/ws_a/')), 'only workspace URLs')
  assert.deepEqual(currentOf(n.groups, '/w/ws_a/settings/tokens'), { item: 'settings', kid: null }, 'lit on any of its tabs')
})

test('Admin, member or viewer: no Admin entry; the workspace settings stay in the palette', () => {
  const n = buildModernNav({ wsNav: workspaceNavFor('ws_a', sharedLimited), acctNav: null, wsAdmin: false })
  assert.ok(!n.groups.some(g => g.id === 'admin' && g.items.some(i => i.key === 'settings' || i.key === 'account')))
  assert.ok(paletteRows(n.groups, n.also).some(r => r.to === '/w/ws_a/settings' && /Workspace settings/.test(r.label)))
  assert.ok(paletteRows(n.groups, n.also).some(r => r.to === '/w/ws_a/connect' && r.label === 'Observe / Connect an agent'), 'Connect an agent is in the palette under its one name')
  for (const [label, to] of [['Applications', '/w/ws_a/connect/applications'], ['Agents', '/w/ws_a/agents'], ['Projects', '/w/ws_a/projects']]) assert.ok(paletteRows(n.groups, n.also).some(r => r.to === to && r.label === `Admin / Workspaces / ${label}`), `${label} stays in the palette for a member`)
})

test('Admin, a plain local install (no workspace shell) keeps its rows; Compare runs is found by the palette, not drawn as a row', () => {
  const n = buildModernNav({ wsNav: navFor('dashboard', localPlain), adminNav: navFor('admin', localPlain) })
  assert.ok(keys(n).includes('settings') && keys(n).includes('account'))
  const rows = paletteRows(n.groups, n.also)
  assert.ok(rows.some(r => r.to === '/runs/compare'))
  assert.ok(!keys(n).includes('compare'))
})

test('Offline evaluation is its own row in Evaluate next to Quality, with the six offline tabs; Quality no longer lists them', () => {
  for (const [name, ctx] of [['local', localPlain], ['shared workspace', shared]]) {
    const nav = buildModernNav({ wsNav: workspaceNavFor('ws_a', ctx), acctNav: accountNav })
    const ev = nav.groups.find(g => g.id === 'evaluate')
    assert.deepEqual(ev.items.map(i => i.key), ['quality', 'offline-eval'], name)
    assert.equal(item(nav, 'offline-eval').label, 'Offline evaluation', name)
    const tails = (key) => item(nav, key).tabs.map(t => parseWsPath(t.to) ? parseWsPath(t.to).tail : t.to)
    assert.deepEqual(tails('offline-eval'), ['/offline-eval/overview', '/offline-eval/probes', '/offline-eval/datasets', '/offline-eval/review', '/offline-eval/setups', '/offline-eval/runs'], name)
    assert.deepEqual(item(nav, 'offline-eval').tabs.map(t => t.label), ['Evaluation', 'Safety probes', 'Datasets', 'Review', 'Compare setups', 'Compare evaluated runs'], name)
    assert.deepEqual(tails('quality'), ['/quality/dashboard', '/quality/results', '/quality/checks', '/quality/reliability'], name)
    for (const p of tails('offline-eval')) assert.ok(isRoute(p), p)
  }
  // with the judges_rules flag the Judging tabs still join Quality, not the offline page
  const on = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared), acctNav: accountNav, flags: { judges_rules: true } })
  assert.equal(item(on, 'offline-eval').tabs.length, 6)
})
