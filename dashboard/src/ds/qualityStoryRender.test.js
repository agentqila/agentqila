// Render test of the Quality hub's Why/Do per tab (plan 2026-11-08 slice S6).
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

test('Quality hub: one Why/Do per tab with its privilege', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-qualstory-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
import QualityHub from ${P('pages', 'hubs', 'QualityHub.jsx')}
import OfflineEvalHub from ${P('pages', 'hubs', 'OfflineEvalHub.jsx')}
import { useStore } from ${P('store.js')}
const at = (path, Hub = QualityHub) => renderToString(<MemoryRouter initialEntries={[path]}><Routes><Route path="*" element={<Hub />} /></Routes></MemoryRouter>)
Object.assign(useStore.getInitialState(), { user: { role: 'viewer' }, catalogContext: { role: 'viewer', mode: 'local' } })
const out = { setups: at('/offline-eval/setups', OfflineEvalHub), results: at('/quality'), checks: at('/w/ws1/quality/checks'), datasets: at('/offline-eval/datasets', OfflineEvalHub) }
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
    for (const k of Object.keys(h)) assert.equal((h[k].match(/data-testid="why-do"/g) || []).length, 1, k)
    assert.ok(h.setups.includes('Promote the winning setup') && h.setups.includes('Needs config (admin) privilege'))
    assert.ok(h.results.includes('href="/offline-eval/setups"') && h.results.includes('Compare two setups'))
    assert.ok(h.checks.includes('href="/w/ws1/offline-eval/runs"'))
    assert.ok(h.datasets.includes('Needs write privilege'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
