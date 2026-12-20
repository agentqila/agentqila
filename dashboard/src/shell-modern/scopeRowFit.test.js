// A scope tree row at 290px: a long organization name, a four-digit spend and a two-digit workspace count must all show. Structure and
// CSS are checked here (no layout engine in node): the name is the only part that gives way; count, issue dot, "+" slot and spend are flex:none.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))
const css = readFileSync(join(DASH, 'src', 'shell-modern', 'modern.css'), 'utf8')
const rule = (sel) => { const i = css.lastIndexOf(sel + '{'); assert.ok(i >= 0, sel); return css.slice(i, css.indexOf('}', i) + 1) }

test('the count chip, the issue dot, the plus slot and the spend never shrink; only the name gives way', () => {
  assert.match(rule('.mx .mx-st-nm'), /flex:1 1 0;min-width:6ch/)
  for (const sel of ['.mx .mx-st-cnt', '.mx .mx-st-ct']) assert.match(rule(sel), /flex:none/, sel)
  assert.match(rule('.mx .mx-st-dot,.mx .mx-st-bar,.mx .mx-st-tag'), /flex:none/)
  const plus = css.slice(css.lastIndexOf('.mx .mx-st-plus.hov,.mx .mx-st-rw:hover'))
  assert.match(plus, /position:static/)
  assert.match(plus, /opacity:0/)   // reserved: it takes its room all the time, so hover shifts nothing and never covers the number
  assert.ok(!/\.mx-st-ct\{[^}]*position:absolute/.test(css))
})

test('width budget at 290px: the fixed parts leave room for a readable name', () => {
  const sidebar = 290 - 2 * 10          // .mx-sidebar padding
  const indent = 16 * 1                  // one level under the organization
  const fixed = 16 /*chevron*/ + 20 /*icon*/ + (6 + 6 + 2 * 7.2) /*count chip, 2 digits*/ + 8 /*dot*/ + 18 /*plus slot*/ + 5 * 7.2 /*"$2.5k" at 12px*/
  const gaps = 8 * 6
  const left = sidebar - indent - fixed - gaps
  assert.ok(left >= 6 * 7.2 + 20, `the name has ${Math.round(left)}px (needs at least ~63)`)
})

test('SSR: the count is a sibling of the ellipsised name, the spend is compact with the exact figure in its title', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-row-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { ScopeSidebarView } from ${P('shell-modern', 'ScopeSidebar.jsx')}
import { buildTree } from ${P('ds', 'scopeTree.js')}
import { emptyScopePrefs } from ${P('ds', 'scopePrefs.js')}
import { sampleGroups } from ${P('ds', 'scopeTree.fixtures.js')}
const long = 'Acme International Holdings and Subsidiaries of the Greater Metropolitan Region'
const nodes = [
  { id: 'org', kind: 'org', name: long, parent_id: null, badges: { workspaces: 12, spend_usd: 2504.31, issues: 1 }, has_children: true },
  { id: 'dep_a', kind: 'department', name: 'General', parent_id: 'org', badges: { workspaces: 3, spend_usd: 18.4 }, has_children: true },
  { id: 'ws_a', kind: 'workspace', name: 'Claude Code', parent_id: 'dep_a', badges: { spend_usd: 4 } },
]
const tree = buildTree(nodes)
const html = renderToString(<MemoryRouter><ScopeSidebarView groups={sampleGroups('ws_a')} pathname="/w/ws_a/runs" debugOn={false} incidentBadge={null} onNavigate={() => {}} sharedPaths fallback={null} status="ready" tree={tree} prefs={emptyScopePrefs()} setPrefs={() => {}} search={() => {}} /></MemoryRouter>)
console.log('@@' + JSON.stringify({ html }))
`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error', loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')], plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }] })
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }), innerWidth: 1400, localStorage }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const html = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2)).html.replace(/<!-- -->/g, '')
    assert.match(html, /<span class="mx-st-nm">Acme International[^<]*<\/span><small class="mx-st-cnt"[^>]*>12<\/small>/, 'the count follows the name, not inside it')
    assert.ok(html.includes('class="mx-st-ct" title="$2,504.31 this month">$2.5k</span>'), 'compact spend, exact figure in the tooltip')
    assert.ok(html.includes('>$18.4</span>'))
    assert.ok(html.indexOf('mx-st-plus hov') < html.indexOf('class="mx-st-ct"'), 'the plus sits left of the spend')
    assert.ok(html.includes('mx-st-dot'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
