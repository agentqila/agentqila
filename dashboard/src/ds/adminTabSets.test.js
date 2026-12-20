// One sidebar row per set of pages that has an in-page tab strip (2026-11-23 admin submenu audit), the console opens on the organization tree,
// the tree is the first row in every mode that has one, and a local install shows the real (small) tree with the sample-organization card.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { ADMIN_TAB_SETS, ADMIN_PAGES, ADMIN_GROUPS, adminSections, withTabs, adminSearchRows, WORKSPACE_SECTION, workspaceTabPaths, adminPath } from './navLayout.js'
import { navActive } from './sidebarNav.js'
import { accountNav, accountNavFor, NAV } from '../shell.js'
import { adminHomeTo } from './adminHome.js'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))
const localWs = { mode: 'local', role: 'admin', org_wide: true, workspace_ui: true }

test('a tab-set member has no sidebar row of its own, in any mode: its set row carries it as a tab and keeps its URL, key and label', () => {
  for (const set of ADMIN_TAB_SETS) for (const mode of ['shared', 'local', 'plain'].filter(m => ADMIN_PAGES[set.host][m] && (!set.modes || set.modes.includes(m)))) {
    const rows = adminSections(mode).flatMap(s => s.items)
    const host = rows.find(i => i.key === set.host)
    assert.ok(host, `${mode}: the ${set.label} row`)
    assert.equal(host.label, set.label)
    assert.deepEqual(host.tabs.map(t => t.key), set.members.filter(m => ADMIN_PAGES[m][mode]))
    for (const m of set.members.filter(k => k !== set.host)) assert.ok(!rows.some(r => r.key === m || r.to === ADMIN_PAGES[m][mode]), `${mode}: ${m} is a tab, not a row`)
    for (const t of host.tabs) { assert.equal(t.to, ADMIN_PAGES[t.key][mode]); assert.ok(ADMIN_PAGES[t.key].label) }   // no page vanishes: same URL, same page label
    assert.equal(new Set(ADMIN_GROUPS.flatMap(g => g.pages)).size, Object.keys(ADMIN_PAGES).length, 'every page is still in a group')
  }
})

test('the dissolved Build group: Clients, Applications, Agents and Projects are tabs of the Workspaces row (Client setup in a plain install), keeping their URLs, in the order of the workspace Setup tab', () => {
  for (const nav of [accountNav, accountNavFor(localWs)]) {
    const host = nav.flatMap(s => s.items).find(i => i.key === 'workspaces')
    assert.equal(host.label, 'Workspaces')
    assert.deepEqual(host.tabs.map(t => [t.label, t.to]), [['Workspaces', host.to], ['Connect an agent', '/connect'], ['Applications', '/connect/applications'], ['Agents', '/agents'], ['Projects', '/projects']])
    assert.deepEqual(host.tabs.slice(1).map(t => t.navKey), ['connect', 'applications', 'agents', 'projects'], 'the tabs keep the dashboard page keys (role views)')
    for (const to of ['/connect', '/connect/applications', '/agents', '/projects']) assert.ok(!nav.flatMap(s => s.items).some(i => i.to === to), `${to} is a tab, not a row`)
    assert.equal(navActive(host, '/w/ws_a/agents'), true, 'the workspace form of a tab lights the row')
    assert.equal(navActive(host, '/w/ws_a/connect/applications'), true)
  }
  assert.ok(!NAV.admin.flatMap(s => s.items).some(i => i.to === '/connect'), 'a plain install: Connect an agent is the Observe row, not an Admin row')
  assert.ok(!adminSearchRows('shared').some(r => ['/connect', '/agents', '/projects'].includes(r.to)), 'the page search names these pages by their own names, once')
})

test('the page search and the guide still reach every tab of a set', () => {
  const found = adminSearchRows('shared').map(r => r.to)
  for (const k of ADMIN_TAB_SETS[0].members) assert.ok(found.includes(ADMIN_PAGES[k].shared), k)
  const flat = withTabs(accountNav).flatMap(s => s.items).map(i => i.key)
  for (const k of ADMIN_TAB_SETS[0].members) assert.ok(flat.includes(k), k)
})

test('the one sidebar row stays lit on every one of its tabs (Classic), and only on them', () => {
  const host = accountNav.flatMap(s => s.items).find(i => i.key === 'configuration')
  for (const t of host.tabs) assert.equal(navActive(host, t.to), true, t.to)
  assert.equal(navActive(host, '/account/privacy/custody/x'), true)
  assert.equal(navActive(host, '/account/features'), false)
  const other = accountNav.flatMap(s => s.items).find(i => i.key === 'features')
  assert.equal(navActive(other, '/account/privacy'), false)
  const plain = NAV.admin.flatMap(s => s.items).find(i => i.key === 'configuration')
  assert.equal(navActive(plain, '/settings/telemetry/schema'), true)
})

test('the workspace settings row owns the five pages of its tab strip', () => {
  assert.equal(WORKSPACE_SECTION.pages.length, 5)
  assert.deepEqual(workspaceTabPaths('/w/ws_a/settings'), ['/w/ws_a/settings/members', '/w/ws_a/settings/catalogs', '/w/ws_a/settings/tokens', '/w/ws_a/settings/evaluation'])
})

// 2026-12-13: People and access is now the first group (the setup order, ds/adminOrder.test.js); the tree is still where the console opens.
test('the Organization tree is where the Admin console opens (its group heading) in shared mode and in a local install with workspaces; a plain install has no tree', () => {
  for (const nav of [accountNav, accountNavFor(localWs)]) {
    assert.equal(nav[0].section, '', 'Get started is the one row above the groups')
    const org = nav.find(s => s.section === 'Organization')
    assert.ok(!org.items.some(i => i.key === 'organization-tree'), 'the tree has no row')
    assert.ok(org.to.endsWith('/organization'), 'the Organization heading opens the tree')
    assert.equal(adminHomeTo(nav), org.to, 'the console opens on the tree')
  }
  assert.ok(!NAV.admin.flatMap(s => s.items).some(i => i.key === 'organization-tree'), 'a plain install (no workspaces) has no organization levels to draw')
  for (const nav of [accountNav, accountNavFor(localWs)]) for (const s of nav.filter(x => x.section)) assert.ok(s.items.length >= (s.section === 'Organization' ? 2 : 3) && s.items.length <= 7, `${s.section}: ${s.items.length}`)
})

test('render: the local organization tree card, the Instance settings tabs per mode, and the Admin home link', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-tabsets-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { OrgTreeIntroView } from ${P('components', 'ds', 'OrgTreeIntro.jsx')}
import { SettingsTabs } from ${P('pages', 'settings', 'SettingsPages.jsx')}
const R = (el, at = '/') => renderToString(<MemoryRouter initialEntries={[at]}>{el}</MemoryRouter>)
const out = { intro: R(<OrgTreeIntroView />), plain: R(<SettingsTabs />, '/settings/telemetry/schema') }
console.log('@@' + JSON.stringify(out))
`)
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split(String.fromCharCode(10)).find(l => l.startsWith('@@')).slice(2))
    assert.match(h.intro, /Organization &gt; Department &gt; Workspace &gt; Agents/)
    assert.match(h.intro, /Load a sample organization to see it filled in/)
    for (const level of ['Organization', 'Department', 'Workspace']) assert.match(h.intro, new RegExp(`<span[^>]*>${level}</span>: `))
    assert.equal((h.intro.match(/<li>/g) || []).length, 3, 'three lines, one per level')
    // the strip is the way between the Instance settings pages: each tab at the URL of this install's mode
    assert.match(h.plain, /href="\/settings\/telemetry\/schema"/); assert.match(h.plain, /href="\/settings\/privacy\/custody"/)
    assert.match(h.plain, /<a[^>]*aria-current="page"[^>]*href="\/settings\/telemetry\/schema"|<a[^>]*href="\/settings\/telemetry\/schema"[^>]*aria-current="page"/, 'the open tab is the lit one')
    assert.equal((h.plain.match(/aria-current="page"/g) || []).length, 1, 'only one tab is lit')
    assert.equal(adminPath('telemetry-schema', 'shared'), '/account/telemetry/schema'); assert.equal(adminPath('custody', 'shared'), '/account/privacy/custody')
    assert.equal(adminPath('evaluation-settings', 'local'), '/settings/evaluation'); assert.equal(adminPath('privacy', 'plain'), '/settings/privacy')
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
