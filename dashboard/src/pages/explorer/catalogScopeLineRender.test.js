// The Context catalog scope line at each level (workspace, department, organization), the empty state, and the widen / back buttons.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('scope line: one line per level with its counts, widen only below the organization, honest empty state with a bind link', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-scope-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { ScopeLineView } from ${P('pages', 'explorer', 'CatalogScopeLine.jsx')}
const R = (p) => renderToString(<MemoryRouter><ScopeLineView onWiden={() => {}} onNarrow={() => {}} {...p} /></MemoryRouter>)
const ws = { level: 'workspace', id: 'ws_cc', name: 'Claude Code', department: { id: 'dep_gen', name: 'General' }, counts: { catalogs: 2, namespaces: 5 } }
console.log('@@' + JSON.stringify({
  ws: R({ info: ws }),
  dept: R({ info: { level: 'department', id: 'dep_gen', name: 'General', counts: { catalogs: 3, namespaces: 7 } } }),
  org: R({ info: { level: 'org', counts: { catalogs: 4, namespaces: 9 } } }),
  widened: R({ info: { level: 'org', counts: { catalogs: 4, namespaces: 9 } }, widened: true }),
  empty: R({ info: { ...ws, counts: { catalogs: 0, namespaces: 0 } } }),
  none: R({ info: null }),
}))
`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error', loader: { '.js': 'jsx', '.css': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')] })
    writeFileSync(join(dir, 'run.cjs'), `global.window = { location: { pathname: '/', search: '' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    assert.ok(h.ws.includes('Showing: Workspace Claude Code · Department General') && /2 catalogs · 5 namespaces/.test(h.ws.replace(/<!-- -->/g, '')))
    assert.ok(h.ws.includes('data-testid="catalog-widen"'), 'a workspace can widen to the organization')
    assert.ok(h.dept.includes('Showing: Department General') && h.dept.includes('data-testid="catalog-widen"') && /3 catalogs · 7 namespaces/.test(h.dept.replace(/<!-- -->/g, '')))
    assert.ok(h.org.includes('Showing: Organization') && !h.org.includes('catalog-widen') && !h.org.includes('catalog-narrow'))
    assert.ok(h.widened.includes('data-testid="catalog-narrow"'), 'after widening there is a way back')
    assert.ok(h.empty.includes('data-testid="catalog-scope-empty"') && h.empty.includes('No catalogs are bound to this workspace yet.') && h.empty.includes('href="/w/ws_cc/settings/catalogs"'))
    assert.ok(!h.ws.includes('catalog-scope-empty'))
    assert.equal(h.none, '')
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

test('the explorer shows the scope line above both columns; the tree read carries the level (modern and Classic share this page)', () => {
  const ex = readFileSync(join(DASH, 'src', 'pages', 'explorer', 'Explorer.jsx'), 'utf8')
  assert.ok(ex.includes('<CatalogScopeLine onChange={reloadTree} />') && ex.includes('data-testid="catalog-page"'))
  const api = readFileSync(join(DASH, 'src', 'api.js'), 'utf8')
  assert.ok(api.includes('catalogScopeFor(') && api.includes('headers[CATALOG_SCOPE_HEADER] = cs'))
  const wapi = readFileSync(join(DASH, 'src', 'workspaceApi.js'), 'utf8')
  assert.ok(wapi.includes('setScopeInfo(d && d.scope ? d.scope : null)'))
})
