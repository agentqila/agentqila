// Render test of the Safety hub's Why/Do per tab, and of the ?rule= / ?tool= links (plan 2026-11-08 slice S5).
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

test('Safety hub: one action per tab with its privilege; rule and tool links', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-safestory-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
import SafetyHub from ${P('pages', 'hubs', 'SafetyHub.jsx')}
import { useStore } from ${P('store.js')}
const at = (path) => renderToString(<MemoryRouter initialEntries={[path]}><Routes><Route path="*" element={<SafetyHub />} /></Routes></MemoryRouter>)
Object.assign(useStore.getInitialState(), { user: { role: 'viewer' }, catalogContext: { role: 'viewer', mode: 'local' } })
const out = { guardRule: at('/guard?rule=r1'), guard: at('/guard'), approvals: at('/guard/approvals'), toolsWs: at('/w/ws1/guard/tools?tool=Read'), alerts: at('/guard/alerts') }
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
    assert.ok(h.guardRule.includes('data-testid="why-do"') && h.guardRule.includes('Edit rule r1') && h.guardRule.includes('Needs rule write privilege'))
    assert.ok(h.guard.includes('Open the rules') && h.guard.includes('href="/guard?tab=rules"'))
    assert.ok(h.approvals.includes('Approve or reject') && h.approvals.includes('Needs write privilege'))
    assert.ok(h.toolsWs.includes('href="/w/ws1/guard/tools?tool=Read"') && h.toolsWs.includes('Show decisions for Read'))
    assert.ok(h.alerts.includes('Retry failed deliveries') && h.alerts.includes('Needs admin privilege'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
