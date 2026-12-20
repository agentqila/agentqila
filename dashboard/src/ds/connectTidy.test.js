// The Connect hub's words (one constants module), its per-tab description lines, the Applications tab in local mode (an
// explanation, no API call) and the Sources <-> Control tower cross-links.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { CONNECT_TITLE, CONNECT_DESC, CONNECT_TABS } from './connectLabels.js'
import { PAGE_NAMES } from '../shell.js'
import { drillTargets } from './controlTower.js'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('labels: one module feeds the route titles; route ids stay', () => {
  assert.equal(CONNECT_TITLE, 'Connect an agent')
  assert.equal(CONNECT_TABS.connect.label, 'Copy settings')
  assert.deepEqual(Object.keys(CONNECT_TABS), ['applications', 'connect', 'sources', 'routing', 'playground'])
  assert.equal(PAGE_NAMES['/connect'], 'Connect an agent')
  assert.equal(PAGE_NAMES['/connect/sources'], CONNECT_TABS.sources.label)
  assert.equal(PAGE_NAMES['/connect/routing'], 'Clients & routing')
  assert.ok(Object.values(CONNECT_TABS).every((t) => t.label && t.desc.endsWith('.')) && CONNECT_DESC.endsWith('.'))
})

test('drill targets: the Control tower and the Sources tab, per mode', () => {
  assert.equal(drillTargets({ mode: 'local' }).controlTower, '/control-tower')
  assert.equal(drillTargets({ mode: 'local' }).sources, '/connect/sources')
  assert.equal(drillTargets({ mode: 'shared', ws: 'ws_a' }).controlTower, '/account/monitor')
  assert.equal(drillTargets({ mode: 'shared', ws: 'ws_a' }).sources, '/w/ws_a/connect/sources')
})

test('hub render: title, description and tab intros; Applications explains local mode; Sources links to the Control tower', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-conntidy-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
import ConnectHub from ${P('pages', 'hubs', 'ConnectHub.jsx')}
import { NoWorkspace } from ${P('components', 'ds', 'ApplicationsPanel.jsx')}
import { useStore } from ${P('store.js')}
Object.assign(useStore.getInitialState(), { user: { role: 'admin' }, catalogContext: { role: 'admin', mode: 'local', org_wide: true } })
const hub = (path) => renderToString(<MemoryRouter initialEntries={[path]}><Routes><Route path="*" element={<ConnectHub />} /></Routes></MemoryRouter>)
const out = {}
for (const t of ['', '/applications', '/sources', '/routing', '/playground']) out[t || 'connect'] = hub('/connect' + t)
out.noWsShared = renderToString(<MemoryRouter><NoWorkspace mode="shared" /></MemoryRouter>)
out.noWsLocal = renderToString(<MemoryRouter><NoWorkspace mode="local" /></MemoryRouter>)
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
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    const ids = { connect: 'connect', '/applications': 'applications', '/sources': 'sources', '/routing': 'routing', '/playground': 'playground' }
    const key = { connect: 'connect', applications: '/applications', sources: '/sources', routing: '/routing', playground: '/playground' }
    for (const [id, t] of Object.entries(CONNECT_TABS)) {
      const html = h[id === 'connect' ? 'connect' : key[id].slice(1) && key[id]]
      assert.ok(html.includes(`data-testid="connect-intro-${id}"`) && html.includes(t.desc.replace(/'/g, '&#x27;')), id)
      assert.ok(html.includes(`>${t.label.replace('&', '&amp;')}<`), `tab label ${id}`)
    }
    assert.ok(h.connect.includes('>Connect an agent</h1>') && h.connect.includes(CONNECT_DESC))
    assert.equal((h.connect.match(/<h1/g) || []).length, 1, 'one page heading, the hub one') ; assert.ok(h.connect.includes('data-testid="connect-page"'))
    assert.ok(h['/applications'].includes('data-testid="applications-local-note"') && h['/applications'].includes('href="/connect"'))
    assert.ok(!h['/applications'].includes('data-testid="applications-panel"'))
    assert.ok(h.noWsLocal.includes('applications-local-note') && !h.noWsShared.includes('applications-local-note') && h.noWsShared.includes('Select a workspace'))
    assert.ok(h['/sources'].includes('href="/control-tower"') && h['/sources'].includes('Overall platform health, with problems to fix, is on the'))
    assert.ok(h['/sources'].includes('data-testid="sources-panel"'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
