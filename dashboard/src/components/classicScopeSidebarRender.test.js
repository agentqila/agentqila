// Server render of the Classic scope tree sidebar (slice S3) with a loaded tree: tree roles, Workspace | Admin tabs, only the selected folder's
// pages in compact groups, focus on the branch, stars and recents, the one help line, nothing modern-only, and the fallbacks (today's flat menu).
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

test('classic scope tree sidebar: rows, roles, compact pages, tabs, stars, help line, fallbacks', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-classic-scope-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { ClassicScopeSidebarView } from ${P('components', 'ClassicScopeSidebar.jsx')}
import { buildTree } from ${P('ds', 'scopeTree.js')}
import { emptyScopePrefs } from ${P('ds', 'scopePrefs.js')}
import { sampleGroups, sampleNodes, bigNodes } from ${P('ds', 'scopeTree.fixtures.js')}
const noop = () => {}
const tree = buildTree(sampleNodes())
const base = { adminTo: '/account/organization', groups: sampleGroups('eng-prod'), pathname: '/w/eng-prod/runs', debugOn: false, incidentBadge: null, sharedPaths: true, fallback: <div data-testid="flat">FLAT</div>, setPrefs: noop, search: noop }
const R = (p) => renderToString(<MemoryRouter initialEntries={[p.pathname || base.pathname]}><ClassicScopeSidebarView {...base} {...p} /></MemoryRouter>)
const ready = R({ status: 'ready', tree, prefs: emptyScopePrefs() })
const withPrefs = R({ status: 'ready', tree, prefs: { ...emptyScopePrefs(), stars: ['eng-dev'], hidden: ['n:fin', 'p:ws|quality', 'g:ws|govern'], recent: ['support-bot'] } })
const loading = R({ status: 'loading', tree: null, prefs: emptyScopePrefs() })
const failed = R({ status: 'error', tree: null, prefs: emptyScopePrefs() })
const none = R({ status: 'none', tree, prefs: emptyScopePrefs() })
const admin = R({ status: 'ready', tree, prefs: emptyScopePrefs(), area: 'account', pathname: '/account/users' })
const adminArea = R({ status: 'ready', tree, prefs: emptyScopePrefs(), area: 'account', backTo: '/w/eng-prod/overview', pathname: '/account/organization' })
const member = R({ status: 'ready', tree, prefs: emptyScopePrefs(), groups: sampleGroups('eng-prod').filter(g => g.id !== 'admin') })
const noOrgView = R({ status: 'ready', tree, prefs: emptyScopePrefs(), groups: sampleGroups('eng-prod').map(g => g.id === 'observe' ? { ...g, items: g.items.map(i => i.key === 'incidents' ? { ...i, disabled: true } : i) } : g), pathname: '/w/eng-prod/incidents' })
const big = R({ status: 'ready', tree: buildTree(bigNodes()), prefs: emptyScopePrefs(), pathname: '/' })
console.log('@@' + JSON.stringify({ ready, withPrefs, loading, failed, none, admin, member, noOrgView, big, adminArea }))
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
    assert.ok(r.includes('role="tree"') && r.includes('role="treeitem"') && r.includes('role="group"') && r.includes('role="tablist"') && r.includes('role="tab"'))
    assert.ok(r.includes('data-testid="classic-tab-ws"') && !r.includes('data-testid="classic-tab-admin"'), 'Workspace tab only')
    assert.ok(r.includes('Acme Corp') && r.includes('Engineering') && r.includes('eng-prod'))
    // focus on the branch: the other departments fold into "Show 3 others"
    assert.ok(r.includes('Show 3 others in Acme Corp') && !r.includes('Finance') && !r.includes('Customer Support'))
    // only the selected folder (eng-prod) shows pages, compact: the Observe group and only the current page
    assert.ok(r.includes('href="/w/eng-prod/runs"') && !r.includes('href="/w/eng-prod/incidents"'))
    assert.ok(r.includes('Show 3 more groups'))
    assert.match(r, /aria-current="page"/)
    assert.ok(r.includes('Find a workspace') && r.includes('6 workspaces'))
    // the red issue dot rolls up to the department and the organization
    assert.ok((r.match(/data-testid="issue-dot"/g) || []).length >= 3)
    // the one help line says what is only in the modern interface; nothing modern-only is drawn
    assert.ok(r.includes('are in the modern interface') && r.includes('aria-describedby="classic-scope-help"') && r.includes('title="Drag and drop'))
    assert.ok(!r.includes('draggable') && !r.includes('Right-click') && !r.includes('data-testid="scope-eye"') && !r.includes('role="menu"') && !r.includes('mx-st'))

    // stars and recents show; what the person hid in the modern interface never hides anything here
    const p = h.withPrefs
    assert.ok(p.includes('Starred (1/8)') && p.includes('Recent') && p.includes('support-bot') && p.includes('Show 1 other in Engineering') && p.includes('eng-dev'))
    assert.ok(p.includes('Show 3 others in Acme Corp') && !p.includes('Show hidden items'))
    assert.ok(p.includes('Show 3 more groups'), 'a hidden group is still listed in Classic')

    assert.ok(h.admin.includes('data-testid="classic-tab-admin"'))
    // the Admin area (even on the organization tree, a page with no console row): Admin tab only, no workspace group or Overview row
    assert.ok(h.adminArea.includes('data-testid="classic-tab-admin"') && !h.adminArea.includes('data-testid="classic-tab-ws"'), 'only the Admin tab')
    assert.ok(!h.adminArea.includes('Observe') && !h.adminArea.includes('Overview'), 'no workspace group or Overview in the Admin area')
    assert.ok(h.adminArea.includes('classic-back-to-workspace') && h.adminArea.includes('href="/w/eng-prod/overview"') && !h.ready.includes('classic-back-to-workspace'), 'Back to Workspace link only in the Admin area')
    assert.ok(h.ready.includes('classic-go-to-admin') && !h.adminArea.includes('classic-go-to-admin'), 'Go to Admin link only outside the Admin area')
    assert.ok(!h.member.includes('data-testid="classic-tab-admin"') && h.member.includes('data-testid="classic-tab-ws"'))
    // an organization-wide page the person may not read is shown disabled, with the reason, never dropped
    assert.ok(h.noOrgView.includes('aria-disabled="true"') && h.noOrgView.includes('Organization-wide view: ask an admin'))

    // the organization with 8 departments: listed, folded under a count
    assert.ok(h.big.includes('Departments (8)') || h.big.includes('Dept 0'))

    // loading, error, no tree: today's flat menu itself, with no wrapper, no busy flag, no message
    for (const k of ['loading', 'failed', 'none']) assert.equal(h[k], '<div data-testid="flat">FLAT</div>', k)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
