// Render test of FindingsStrip over the findings-state workflow (plan 2026-11-08 slice S3, dashboard side).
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

test('findings strip: server state annotates and hides handled findings; actions only when the server keeps state', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-fstrip-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import FindingsStrip from ${P('components', 'ds', 'FindingsStrip.jsx')}
import { useStore } from ${P('store.js')}
const findings = [
  { key: 'guard.rule_idle:r1', severity: 'high', title: 'Rule r1 fires with no resolutions', occurrences: 20, evidence: [{ kind: 'rule', id: 'r1' }] },
  { key: 'tools.fail_rate:Read', severity: 'medium', title: 'Read fails 31% of calls', occurrences: 9, evidence: [{ kind: 'tool', id: 'Read' }] },
]
const states = { 'guard.rule_idle:r1': { status: 'acknowledged', owner: 'ana', version: 2 }, 'tools.fail_rate:Read': { status: 'fixed', reason: 'schema fixed', version: 1 } }
const at = (view) => renderToString(<MemoryRouter initialEntries={['/guard']}><FindingsStrip domain="security" findings={findings} stateView={view} /></MemoryRouter>)
const out = { server: at({ source: 'server', states }), local: at({ source: 'local', states: {} }), open: at({ source: 'server', states: {} }) }
Object.assign(useStore.getInitialState(), { user: { role: 'viewer' } })
out.viewer = at({ source: 'server', states: {} })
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
    assert.ok(h.server.includes('Rule r1 fires') && !h.server.includes('Read fails'), 'fixed finding hidden')
    assert.ok(h.server.includes('Acknowledged · Owner ana'))
    assert.ok(h.server.includes('data-testid="findings-handled"') && h.server.includes('1 handled'))
    assert.ok(h.open.includes('data-testid="finding-action-ack"') && h.open.includes('Snooze 1 day'))
    assert.ok(h.local.includes('Workflow state unavailable') && !h.local.includes('finding-action-ack') && h.local.includes('Read fails'))
    assert.ok(h.viewer.includes('Needs write privilege') && /data-testid="finding-action-ack"[^>]*disabled/.test(h.viewer))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
