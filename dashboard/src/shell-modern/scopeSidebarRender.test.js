// Server render of the scope tree sidebar with a loaded tree: roles (tree, treeitem, group, tablist), the compact pages of the selected
// folder, the Workspace | Admin tabs, the eye button and hidden items, stars, and the fallbacks (loading, error, no tree).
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

test('scope tree sidebar: rows, roles, compact pages, tabs, hidden items, fallbacks', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-scope-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { ScopeSidebarView } from ${P('shell-modern', 'ScopeSidebar.jsx')}
import { buildTree } from ${P('ds', 'scopeTree.js')}
import { emptyScopePrefs } from ${P('ds', 'scopePrefs.js')}
import { sampleGroups, sampleNodes } from ${P('ds', 'scopeTree.fixtures.js')}
const noop = () => {}
const tree = buildTree(sampleNodes())
const base = { adminTo: '/account/organization', groups: sampleGroups('eng-prod'), pathname: '/w/eng-prod/runs', debugOn: false, incidentBadge: null, onNavigate: noop, sharedPaths: true, fallback: <div data-testid="flat">FLAT</div>, setPrefs: noop, search: noop }
const R = (p) => renderToString(<MemoryRouter initialEntries={[p.pathname || base.pathname]}><ScopeSidebarView {...base} {...p} /></MemoryRouter>)
const ready = R({ status: 'ready', tree, prefs: emptyScopePrefs() })
const withPrefs = R({ status: 'ready', tree, prefs: { ...emptyScopePrefs(), stars: ['eng-dev'], hidden: ['n:fin', 'p:ws|quality'], recent: ['support-bot'] } })
const loadingTree = R({ status: 'loading', tree: null, prefs: emptyScopePrefs() })   // nothing remembered: a tree install's first refresh
localStorage.setItem('cc.scope-shape', 'flat')
const loadingFlat = R({ status: 'loading', tree: null, prefs: emptyScopePrefs() })   // a plain install: the flat menu is what ends up there
localStorage.removeItem('cc.scope-shape')
const failed = R({ status: 'error', tree: null, prefs: emptyScopePrefs() })
const admin = R({ status: 'ready', tree, prefs: emptyScopePrefs(), area: 'account', pathname: '/account/users' })
const adminArea = R({ status: 'ready', tree, prefs: emptyScopePrefs(), area: 'account', backTo: '/w/eng-prod/overview', pathname: '/account/organization' })
const memberGroups = sampleGroups('eng-prod').filter(g => g.id !== 'admin')
const member = R({ status: 'ready', tree, prefs: emptyScopePrefs(), groups: memberGroups })
console.log('@@' + JSON.stringify({ ready, withPrefs, loadingTree, loadingFlat, failed, admin, member, adminArea }))
`)
    writeFileSync(join(dir, 'run.cjs'), `const store = new Map()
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

    const r = h.ready
    // the department colour sits on the row, so the icon and the spend bar share it
    assert.match(r, /class="mx-st-row node tone-[0-9a-z]+/)
    // the tree does the switching: no workspace card and no settings gear above it (the flat-menu fallback owns those)
    assert.ok(!r.includes('data-testid="modern-workspace"') && !r.includes('mx-ws-gear') && !r.includes('mx-wsrow'))
    assert.ok(r.includes('role="tree"') && r.includes('role="treeitem"') && r.includes('role="group"') && r.includes('role="tablist"') && r.includes('role="tab"'))
    assert.ok(r.includes('data-testid="scope-tab-ws"') && !r.includes('data-testid="scope-tab-admin"'), 'Workspace tab only')
    assert.ok(r.includes('Acme Corp') && r.includes('Engineering') && r.includes('eng-prod'))
    // focus on the branch: the other departments fold into "Show 3 others"
    assert.ok(r.includes('Show 3 others in Acme Corp'))
    assert.ok(!r.includes('Finance') && !r.includes('Customer Support'))
    // only the selected folder (eng-prod, from the URL) shows pages; compact: Observe and only the current page (Runs)
    assert.ok(r.includes('href="/w/eng-prod/runs"') && !r.includes('href="/w/eng-prod/incidents"'))
    assert.ok(r.includes('Show 3 more groups'))
    assert.match(r, /aria-current="page"/)
    assert.ok(r.includes('Right-click for quick links'), 'the + marks quick links')
    assert.ok(r.includes('Find a workspace') && r.includes('6 workspaces'))
    assert.ok(!r.includes('data-testid="scope-eye"'), 'no eye button while nothing is hidden')
    // the open issue rolls up to the department and the organization
    assert.ok((r.match(/mx-st-dot/g) || []).length >= 3)

    const p = h.withPrefs
    assert.ok(p.includes('Starred (1/8)') && p.includes('Recent') && p.includes('support-bot'))
    assert.ok(p.includes('data-testid="scope-eye"') && p.includes('Show hidden items (2)'))
    assert.ok(!p.includes('Finance') )
    assert.ok(p.includes('Show 1 other in Engineering') && p.includes('eng-dev'))

    // the Admin console page: the Admin tab is chosen and lists console groups at the folder's level
    assert.ok(h.admin.includes('data-testid="scope-tab-admin"'))

    // the Admin area (even on the organization tree, a page with no console row): Admin tab only, no workspace Overview row or tab
    assert.ok(h.adminArea.includes('data-testid="scope-tab-admin"') && !h.adminArea.includes('data-testid="scope-tab-ws"'), 'only the Admin tab')
    assert.ok(!h.adminArea.includes('Observe') && !h.adminArea.includes('Overview'), 'no workspace group or Overview in the Admin area')
    assert.ok(h.adminArea.includes('scope-back-to-workspace') && h.adminArea.includes('href="/w/eng-prod/overview"') && !h.ready.includes('scope-back-to-workspace'), 'Back to Workspace link only in the Admin area')
    assert.ok(h.ready.includes('scope-go-to-admin') && !h.adminArea.includes('scope-go-to-admin'), 'Go to Admin link only outside the Admin area')

    // a person with nothing to administer has no Admin tab
    assert.ok(!h.member.includes('data-testid="scope-tab-admin"') && h.member.includes('data-testid="scope-tab-ws"'))

    // loading: a tree-shaped skeleton (never the flat menu, which flashed before the tree on every refresh); the flat menu only where a plain install remembers it
    assert.ok(h.loadingTree.includes('data-testid="scope-skeleton"') && h.loadingTree.includes('aria-busy="true"') && !h.loadingTree.includes('data-testid="flat"') && !h.loadingTree.includes('scope-error'))
    assert.ok(h.loadingFlat.includes('data-testid="flat"') && h.loadingFlat.includes('aria-busy="true"') && !h.loadingFlat.includes('scope-skeleton'))
    // error: the flat menu and a short message
    assert.ok(h.failed.includes('data-testid="flat"') && h.failed.includes('data-testid="scope-error"') && h.failed.includes('could not be loaded'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
