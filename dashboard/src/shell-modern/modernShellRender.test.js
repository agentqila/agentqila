// Render test of the modern frame and the mode switch: the frame lists the nav groups with real hrefs, marks the current page, shows the
// switch in the user menu and the palette rows; the Classic frames carry the 'Try the modern UI' control; the Classic path renders as before.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('modern frame: groups, current page, switch, palette; classic frames: the try-modern control', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-modern-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { useStore } from ${P('store.js')}
import ModernShell, { Palette, UserMenu } from ${P('shell-modern', 'ModernShell.jsx')}
import AppShellSwitch, { LayoutSwitch } from ${P('shell-modern', 'ShellSwitch.jsx')}
import { buildModernNav, paletteRows } from ${P('shell-modern', 'modernNav.js')}
import { workspaceNavFor, accountNav, navFor } from ${P('shell.js')}
import TopBar from ${P('components', 'TopBar.jsx')}
import Header from ${P('components', 'Header.jsx')}
const user = { username: 'admin', role: 'admin' }
const shared = { mode: 'shared', role: 'admin', org_wide: true, workspace_ui: true, modern_ui: false }
const workspaces = [{ id: 'ws_a', name: 'Alpha', department_name: 'Finance', ws_role: 'admin' }, { id: 'ws_b', name: 'Beta', department_name: 'Ops', ws_role: 'viewer' }]
const crumbs = [{ label: 'Alpha', to: '/w/ws_a' }, { label: 'Cost and savings', to: '/w/ws_a/cost' }]
const noop = () => {}
const top = <TopBar mode="shared" workspace={{ id: 'ws_a', name: 'Alpha' }} workspaces={workspaces} canManage onSwitch={noop} breadcrumbs={crumbs} scope="All bound collections" user={user} notices={[{ id: 'tokens', to: '/w/ws_a/settings/tokens', text: '1 token expires in 3 days' }]} />
const areas = [{ id: 'workspace', label: 'Workspace', to: '/w/ws_a' }, { id: 'account', label: 'Admin', to: '/account' }]
const R = (ctx, path, el) => { Object.assign(useStore.getInitialState(), { catalogContext: ctx, user, workspaces: ctx.mode === 'shared' || ctx.workspace_ui ? workspaces : null }); return renderToString(<MemoryRouter initialEntries={[path]}>{el}</MemoryRouter>) }
const sharedModern = R(shared, '/w/ws_a/cost/savings', <ModernShell area="workspace" areas={areas} nav={workspaceNavFor('ws_a', shared)} topBar={top}><div data-testid="page-body">PAGE</div></ModernShell>)
const accountModern = R(shared, '/account/users', <ModernShell area="account" areas={areas} nav={accountNav} topBar={<TopBar mode="shared" breadcrumbs={crumbs} user={user} />}><div>ACCT</div></ModernShell>)
const local = { mode: 'local', role: 'admin', org_wide: true, workspace_ui: false, modern_ui: false }
const legacyModern = R(local, '/cost', <ModernShell legacy area="workspace" nav={navFor('dashboard', local)}><div>LEG</div></ModernShell>)
const groups = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared), acctNav: accountNav }).groups
const menu = R(shared, '/', <UserMenu user={user} mode="modern" initialOpen />)
const menuClassic = R(shared, '/', <UserMenu user={user} mode="classic" initialOpen />)
const palette = R(shared, '/', <Palette rows={paletteRows(groups)} actions={[{ label: 'Switch to the Classic UI', icon: 'panel', hint: 'Interface', run: noop }]} nodes={[]} ws="ws_a" isAdmin theme="dark" onClose={noop} />)
const classicShared = R(shared, '/w/ws_a/cost', <AppShellSwitch area="workspace" areas={areas} nav={workspaceNavFor('ws_a', shared)} topBar={top}><div>PAGE</div></AppShellSwitch>)
const classicLegacy = R(local, '/cost', <LayoutSwitch><div>PAGE</div></LayoutSwitch>)
console.log('@@' + JSON.stringify({ sharedModern, accountModern, legacyModern, menu, menuClassic, palette, classicShared, classicLegacy }))
`)
    // this test reads the flat menu out of the shell: a browser that last settled on the flat menu (a plain install) draws it while the tree loads
    writeFileSync(join(dir, 'run.cjs'), `const store = new Map([['cc.scope-shape', 'flat']])
global.localStorage = { getItem: k => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k) }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }), innerWidth: 1400 }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))

    // the frame: five groups in order, the page body, the existing page unchanged inside the canvas
    const m = h.sharedModern
    assert.ok(m.includes('data-testid="modern-shell"') && m.includes('data-testid="modern-canvas"') && m.includes('data-testid="page-body"'))
    const order = ['observe', 'evaluate', 'govern', 'context-catalog', 'admin'].map(g => m.indexOf(`data-testid="nav-group-${g}"`))
    assert.ok(order.every(i => i > 0) && [...order].sort((a, b) => a - b).join() === order.join(), 'groups in order')
    // items link to the workspace's real routes; the current tab is marked; its item is an ancestor
    assert.ok(m.includes('href="/w/ws_a/cost"') && m.includes('href="/w/ws_a/runs"') && m.includes('href="/w/ws_a/monitor"'))
    // an in-page tab (Savings) is not a sidebar row: the page's own row (Cost and savings) is the current one
    assert.ok(!m.includes('href="/w/ws_a/cost/savings"'))
    assert.match(m, /<a[^>]*href="\/w\/ws_a\/cost"[^>]*aria-current="page"|aria-current="page"[^>]*href="\/w\/ws_a\/cost"/)
    // the Account console is a group item with every classic account page as a tab
    assert.ok(m.includes('href="/account/departments"') && m.includes('href="/account/users"'))
    // scope-aware Admin: an organization admin sees the Workspace section (settings of ws_a) above the console groups; the gear on the workspace card opens it
    assert.ok(m.includes('data-testid="mx-ws-gear"') && m.includes('href="/w/ws_a/settings"'))
    assert.ok(!m.includes('href="/w/ws_a/settings/members"'), 'the five workspace settings pages are the tabs of ONE sidebar row (Workspace settings), not five rows')
    assert.ok(!m.includes('href="/w/ws_a/runs/compare"'), 'Compare runs is a tab of Runs, not a sidebar row')
    // switcher with department, breadcrumbs, search, scope, theme toggle, user menu
    assert.ok(m.includes('data-testid="modern-workspace"') && m.includes('Alpha') && m.includes('Department: Finance'))
    assert.ok(m.includes('Cost and savings') && m.includes('data-testid="search-button"') && m.includes('data-testid="theme-toggle"') && m.includes('data-testid="user-menu"'))
    assert.ok(m.includes('Ctrl K') && m.includes('data-testid="top-bar-scope"') && m.includes('aria-keyshortcuts="["'))
    // the account area: its own nav item is current; the workspace nav stays reachable
    assert.ok(h.accountModern.includes('href="/w/ws_a/runs"') && h.accountModern.includes('Admin console') && h.accountModern.includes('data-testid="shell-account"'))
    // the Account console's tabs are folded into submenus: only the one holding the open page (/account/users: People and access) starts open
    const heads = h.accountModern.match(/<button[^>]*class="mx-sghead[^"]*"[^>]*>.*?<\/button>/gs) || []
    assert.equal(heads.length, 6, 'the six console task submenus (the Workspace settings page is ONE row, not a submenu)')
    assert.deepEqual(heads.filter(t => t.includes('aria-expanded="true"')).map(t => /<span>([^<]*)<\/span><span class="mx-sgn"/.exec(t)[1]), ['People and access'])
    for (const g of ['People and access', 'Organization', 'Connections', 'Directories and policy', 'Platform settings', 'Security, data and compliance']) assert.ok(heads.some(t => t.includes(`<span>${g}</span>`)), g)
    for (const to of ['/account/roles', '/account/tokens', '/account/audit', '/account/features', '/account/settings', '/account/capabilities', '/account/configuration']) assert.ok(h.accountModern.includes(`href="${to}"`), to)   // folded, still reachable
    for (const to of ['/account/privacy', '/account/telemetry', '/account/evaluation']) assert.ok(!h.accountModern.includes(`href="${to}"`), `${to} is a tab of the Instance settings row, not a sidebar row`)
    // inside the console the other sidebar groups start folded (no scrolling); the group holding the console stays open
    assert.ok(h.accountModern.includes('aria-expanded="false" aria-controls="mx-g-observe"') && h.accountModern.includes('aria-expanded="true" aria-controls="mx-g-admin"'))
    assert.ok(m.includes('aria-expanded="true" aria-controls="mx-g-observe"'), 'outside the console the groups stay open')
    // a local install without workspaces: unprefixed routes, no workspace-only pages
    const l = h.legacyModern
    assert.ok(l.includes('href="/cost"') && l.includes('href="/runs"') && l.includes('href="/control-tower"') && !l.includes('href="/w/'))
    assert.ok(!l.includes('mx-nav-agents') && !l.includes('mx-nav-tools'))   // a plain install's one Admin console row (key account) is its own R1 admin console

    // the switch: Modern | Classic UI in the user menu, pressed state follows the mode
    assert.ok(h.menu.includes('data-testid="ui-mode-switch"') && h.menu.includes('Classic UI') && /data-testid="ui-mode-modern"/.test(h.menu))
    assert.match(h.menu, /aria-pressed="true"[^>]*data-testid="ui-mode-modern"/)
    assert.match(h.menuClassic, /aria-pressed="true"[^>]*data-testid="ui-mode-classic"/)

    // the palette: every nav page and tab with its href, plus the action
    assert.ok(h.palette.includes('data-testid="palette-input"') && h.palette.includes('Govern / Cost and savings / Savings') && h.palette.includes('data-to="/w/ws_a/cost/savings"'))
    assert.ok(h.palette.includes('Admin / Admin console / Users') && h.palette.includes('Switch to the Classic UI'))
    assert.ok((h.palette.match(/data-testid="palette-row"/g) || []).length > 40)

    // Classic frames: the 'Try the modern UI' control in both headers, and no modern frame
    assert.ok(h.classicShared.includes('data-testid="try-modern-ui"') && h.classicShared.includes('Try the modern UI') && !h.classicShared.includes('modern-shell'))
    assert.ok(h.classicLegacy.includes('data-testid="try-modern-ui"') && h.classicLegacy.includes('data-testid="header"') && !h.classicLegacy.includes('modern-shell'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

// Regression: the black-screen / unreadable-content bug, then the light canvas. The canvas used to stay dark in both themes (Classic pages are
// dark Tailwind) and restore the dark tokens; it is now genuinely light in the light theme (modernLight.css remaps the Classic colours), so the
// light tokens flow into it: dark ink, a light canvas, and a light colour scheme for native controls. Dark theme is unchanged.
import { readFileSync } from 'node:fs'
test('modern.css + modernLightBase.css: light theme has a light canvas, dark ink and light native controls', () => {
  const css = readFileSync(join(DASH, 'src', 'shell-modern', 'modern.css'), 'utf8')
  assert.match(css, /\.mx-canvas\{background:var\(--canvas\)/)
  assert.match(css, /\.mx\{[^}]*--canvas:#090d14/, 'the dark canvas is unchanged')
  assert.match(css, /\.mx\[data-theme="light"\]\{--canvas:#ffffff\}/)
  // no rule restores the dark tokens inside the light canvas any more
  assert.doesNotMatch(css, /\.mx\[data-theme="light"\] \.mx-canvas\{[^}]*--tx:#e8ecf4/)
  const base = readFileSync(join(DASH, 'src', 'shell-modern', 'modernLightBase.css'), 'utf8')
  const m = base.match(/\.mx\[data-theme="light"\] :is\(\.mx-canvas,\.mx-lt\)\{([^}]*)\}/)
  assert.ok(m, 'light canvas token rule missing')
  assert.match(m[1], /color:var\(--tx\)/)
  assert.match(m[1], /color-scheme:light/)
  assert.match(m[1], /--cc-text-strong:#0f172a/)
})
// Regression: the top-bar chips (scope selector, live-updates button) hosted Classic components on a hard-coded black pill that stayed black in the
// light theme. They are `.mx-dark.mx-lt`: light fill + hairline in the light theme (and the Classic colour remap applies inside), dark theme unchanged.
test('top-bar chips follow the light theme', () => {
  const css = readFileSync(join(DASH, 'src', 'shell-modern', 'modern.css'), 'utf8')
  assert.match(css, /\.mx \.mx-dark\{[^}]*background:#0d1117/, 'dark theme keeps the dark chip')
  assert.match(css, /\.mx\[data-theme="light"\] \.mx-dark\{background:var\(--s1\);border:1px solid var\(--bd2\);color:var\(--tx\)\}/)
  const jsx = readFileSync(join(DASH, 'src', 'shell-modern', 'ModernShell.jsx'), 'utf8')
  assert.equal((jsx.match(/className="mx-dark mx-lt /g) || []).length, 2, 'both chips opt into the light remap')
  assert.equal((jsx.match(/mx-dark/g) || []).length, 2, 'no chip without mx-lt')
})
