// Route table of a local install: every URL the dashboard served before the workspace shell still resolves, with the flag on
// (CC_LOCAL_WORKSPACES default: the workspace shell) and off (the R1 app, unchanged). Reads App.jsx as text (it is JSX with
// styles, not importable by node) and runs the real redirect function of shell.js over every route.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { legacyRedirect, parseWsPath } from '../shell.js'
import { workspaceShellOn } from './workspaceMode.js'

const APP = readFileSync(new URL('../App.jsx', import.meta.url), 'utf8')

function block(start, end) {
  const a = APP.indexOf(start)
  assert.ok(a >= 0, `App.jsx has ${start}`)
  const b = APP.indexOf(end, a)
  assert.ok(b > a, `App.jsx has ${end} after ${start}`)
  return APP.slice(a, b)
}

const PAGE = [...block('const PAGE_ROUTES = [', '\n]\n').matchAll(/\['([^']+)', </g)].map(m => m[1])
const concrete = p => `/${p.replace(/:\w+/g, 'x1')}`
const LOCAL_PAGES = [...block('const LOCAL_PAGES = [', '\n]\n').matchAll(/\['(\/[^']+)', </g)].map(m => m[1])
const LEGACY = block('function LegacyApp(', '// ── Shared mode with workspaces')
const WS_AREA = block('function WorkspaceArea()', '// /account/* (the Account console)')

const LOCAL_ON = { mode: 'local', role: 'admin', workspace_ui: true }
const LOCAL_OFF = { mode: 'local', role: 'admin', workspace_ui: false }
const ws = [{ id: 'ws_default' }]
const on = url => legacyRedirect(url, '', '', { mode: workspaceShellOn(LOCAL_ON) ? 'shared' : 'local', remembered: null, workspaces: ws })
const off = url => legacyRedirect(url, '', '', { mode: workspaceShellOn(LOCAL_OFF) ? 'shared' : 'local', remembered: null, workspaces: ws })

test('the table is read: the page routes, the local-only pages', () => {
  assert.ok(PAGE.length > 80, `PAGE_ROUTES ${PAGE.length}`)
  assert.deepEqual(LOCAL_PAGES, ['/control-tower', '/settings', '/settings/configuration', '/settings/evaluation', '/settings/incident-detector', '/settings/telemetry',
    '/settings/telemetry/schema', '/settings/telemetry/me', '/settings/privacy', '/settings/privacy/custody'])
})

test('flag off: LegacyApp serves every page route, the unprefixed settings pages, the explorer, tools, control tower and /admin/*; no URL is redirected', () => {
  assert.match(LEGACY, /PAGE_ROUTES\.map/)
  for (const r of ['"/"', '"/settings"', '"/settings/configuration"', '"/settings/evaluation"', '"/settings/incident-detector"', '"/settings/telemetry"', '"/settings/telemetry/schema"',
    '"/settings/privacy/custody"', '"/settings/telemetry/me"', '"/settings/privacy"', '"/context-catalog"', '"/context-catalog/:nodeId"', '"/context-catalog/:nodeId/:tab"', '"/tools"',
    '"/control-tower"']) assert.ok(LEGACY.includes(`path=${r}`), r)
  assert.match(LEGACY, /ADMIN_ROUTES\.map/)
  assert.match(LEGACY, /path="\/account\/\*"/)
  const urls = [...PAGE.map(concrete), '/', '/context-catalog', '/context-catalog/n1', '/context-catalog/n1/access', '/tools', '/control-tower', '/admin', '/admin/users', '/admin/audit',
    ...LOCAL_PAGES, '/account/workspaces', '/w/ws_default/runs']
  for (const u of urls.filter(u => !u.startsWith('/w/'))) assert.equal(off(u), null, u)
  assert.equal(off('/w/ws_default/runs'), '/runs')  // the old local rule stays
  assert.equal(off('/w/ws_default/context-catalog/n1'), '/context-catalog/n1')
})

test('flag on: every old page URL lands in the default workspace on a route the workspace area owns', () => {
  assert.match(WS_AREA, /PAGE_ROUTES\.map/)
  for (const p of PAGE) {
    const url = concrete(p)
    const to = on(url)
    assert.equal(to, `/w/ws_default${url}`, url)
    const inWs = parseWsPath(to)
    assert.equal(inWs.ws, 'ws_default')
    assert.equal(inWs.tail, url)
  }
  // the pages that exist only in the workspace area
  for (const r of ['path="context-catalog"', 'path="context-catalog/:nodeId"', 'path="context-catalog/:nodeId/:tab"', 'path="settings"', 'path="settings/:tab"', 'path="tools"',
    'path="agents"', 'path="projects"', 'path="monitor"']) assert.ok(WS_AREA.includes(r), r)
  assert.equal(on('/'), '/w/ws_default')
  assert.equal(on('/context-catalog'), '/w/ws_default/context-catalog')
  assert.equal(on('/context-catalog/n1'), '/w/ws_default/context-catalog/n1')
  assert.equal(on('/context-catalog/n1/access'), '/w/ws_default/context-catalog/n1/access')
  assert.equal(on('/tools'), '/w/ws_default/tools')
  assert.equal(on('/runs?x=1'.split('?')[0]), '/w/ws_default/runs')
})

test('flag on: /admin, /account and /login keep their URL; the local-only pages have their own routes in front of the redirect', () => {
  for (const u of ['/admin', '/admin/users', '/admin/namespaces', '/admin/grants', '/admin/budgets', '/admin/audit', '/account', '/account/workspaces', '/login']) assert.equal(on(u), null, u)
  const SHARED = block('function SharedApp()', 'export default function App')
  assert.match(SHARED, /LOCAL_PAGES\.map/)
  assert.ok(SHARED.indexOf('LOCAL_PAGES.map') < SHARED.indexOf('path="*"'), 'the local pages come before the catch-all redirect')
  assert.match(SHARED, /path="\/admin\/\*"/)
  assert.match(SHARED, /path="\/account\/\*"/)
  // the local roll-up and settings are not workspace pages: not in the redirect's workspace set, so they must not be swallowed
  for (const u of LOCAL_PAGES) assert.ok(!PAGE.includes(u.slice(1)), u)
})

test('flag on: the account area serves the pages the local navigation lists, and the shared-only ones are gated', () => {
  const ACCOUNT = block('function AccountArea(', '// An unprefixed page URL in shared mode')
  for (const s of ['workspaces', 'departments', 'users', 'roles', 'access-reviews', 'groups', 'catalogs', 'tokens', 'cost', 'audit', 'monitor', 'identity',
    'connectors', 'gateways', 'data-plane', 'tools', 'capabilities', 'agents', 'settings', 'settings/all']) assert.ok(ACCOUNT.includes(`path="${s}"`), s)
  // the All settings view: the old stacked page in shared mode, the searchable Configuration page in a local install; old deep links stay
  assert.match(ACCOUNT, /path="settings\/all" element=\{local \? <Navigate to="\/settings\/configuration" replace \/> : <AllSettings \/>\}/)
  assert.match(ACCOUNT, /path="settings" element=\{local \? <Navigate to="\/settings" replace \/> : <AccountSettings \/>\}/)
  assert.match(APP, /path="\/settings" element=\{<Settings \/>\}/)
  assert.match(APP, /path="\/settings\/configuration" element=\{<ConfigurationPage \/>\}/)
  for (const probe of ['accountIdentity', 'accountConnectors', 'accountGateways', 'accountDataPlane', 'accountTools', 'accountCapabilities', 'accountAgents'])
    assert.ok(ACCOUNT.includes(`probe="${probe}"`), probe)
  for (const probe of ['wsTools', 'wsAgents', 'wsProjects']) assert.ok(WS_AREA.includes(`probe="${probe}"`), probe)
})

test('the shell starts from the gate helper only, and a failed read keeps the R1 app', () => {
  assert.match(APP, /const shellOn = workspaceShellOn\(ctx\)/)
  assert.match(APP, /if \(!shellOn \|\| !Array\.isArray\(workspaces\)\) return <LegacyApp/)
  assert.doesNotMatch(APP, /mode === 'shared' && !wsDone/)
})
