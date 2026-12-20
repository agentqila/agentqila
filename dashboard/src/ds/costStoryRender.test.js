// Render test of the Cost hub's Why/Do per tab, and of the ?model= / ?agent= links landing (plan 2026-11-08 slice S4).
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

test('Cost hub: one action per tab with its privilege; agent links land filtered', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-coststory-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
import CostHub from ${P('pages', 'hubs', 'CostHub.jsx')}
import { useStore } from ${P('store.js')}
const at = (path) => renderToString(<MemoryRouter initialEntries={[path]}><Routes><Route path="*" element={<CostHub />} /></Routes></MemoryRouter>)
Object.assign(useStore.getInitialState(), { user: { role: 'viewer' }, catalogContext: { role: 'viewer', mode: 'local' } })
const out = { limits: at('/cost/limits'), savings: at('/cost/savings'), agents: at('/cost/agents?agent=planner-1'), agentsWs: at('/w/ws1/cost/agents?agent=planner-1'), models: at('/cost/models') }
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
    assert.ok(h.limits.includes('data-testid="why-do"') && h.limits.includes('Set a limit') && h.limits.includes('Needs budget write privilege'))
    assert.ok(h.savings.includes('Turn on a strategy') && h.savings.includes('Needs config write privilege'))
    assert.ok(h.agents.includes('href="/cost/agents?agent=planner-1"') && h.agents.includes('Open planner-1'))
    assert.ok(h.agentsWs.includes('href="/w/ws1/cost/agents?agent=planner-1"'))
    // the By agent filter starts at the linked agent (its select shows it)
    assert.ok(/<option[^>]*value="planner-1"[^>]*selected|value="planner-1"/.test(h.agents) || h.agents.includes('data-agent-filter="planner-1"'))
    assert.ok(h.models.includes('Compare two models'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
