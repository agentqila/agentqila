// The pilot value report page renders from a route fixture (the JSON of GET /api/reports/pilot, produced by the Rust core and
// pinned key-for-key by python/tests/test_pilot_report.py): the four headline numbers, the tools and MCP servers, the window as a
// dropdown, "Switch to enforce" as a plain link to the existing control (no button that changes anything), and every
// unavailable figure worded with its reason, never as zero.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync, readFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))
const FIXTURE = JSON.parse(readFileSync(new URL('./pilotReport.fixture.json', import.meta.url), 'utf8'))

test('the report page renders every figure from the route fixture', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-pilot-'))
  try {
    writeFileSync(join(dir, 'fixture.json'), JSON.stringify(FIXTURE))
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { PilotReportView } from ${P('pages', 'PilotReport.jsx')}
import report from './fixture.json'
const gone = { available: false, reason: 'detector counts are not recorded on this install' }
const none = { ...report, would_deny: { available: false, reason: 'observe-mode records do not exist on this install' }, secrets_pii_caught: { available: false, reason: gone.reason }, top_tools: { available: true, value: [] } }
const R = r => renderToString(<MemoryRouter><PilotReportView report={r} since="7d" onSince={() => {}} /></MemoryRouter>)
console.log('@@' + JSON.stringify({ full: R(report), gaps: R(none) }))
`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error', loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')], plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }] })
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find(l => l.startsWith('@@')).slice(2).replace(/<!-- -->/g, ''))
    const f = h.full
    // the four headline numbers, as the Rust core worded them
    assert.match(f, /data-testid="pilot-tokens"[\s\S]*?2,000/)
    assert.match(f, /Cost saved \(estimate\)[\s\S]*?\$0\.06/)
    assert.match(f, /data-testid="pilot-would_deny"[\s\S]*?>5</)
    assert.match(f, /data-testid="pilot-caught"[\s\S]*?>13</)
    assert.match(f, /an estimate, not an invoice/)
    // lists
    assert.match(f, /data-testid="pilot-tools"[\s\S]*?mcp__db__query/)
    assert.match(f, /data-testid="pilot-servers"[\s\S]*?github/)
    // the window is a dropdown whose options come from the report
    assert.match(f, /<select[^>]*data-testid="pilot-since"/)
    for (const c of FIXTURE.since_choices) assert.match(f, new RegExp(`<option value="${c}"`))
    assert.doesNotMatch(f, /<input/)
    // Switch to enforce: a link to the existing control, never a control that changes a mode
    assert.match(f, /<a[^>]*href="\/account\/setup"[^>]*data-testid="pilot-switch-enforce"|<a[^>]*data-testid="pilot-switch-enforce"[^>]*href="\/account\/setup"/)
    assert.doesNotMatch(f, /<button/)
    assert.match(f, /This report changes nothing/)
    assert.match(f, /aq report pilot --since 7d --format md/)
    // an unavailable figure says so and why; an empty list says none; neither is a zero
    const g = h.gaps
    assert.match(g, /data-testid="pilot-would_deny"[\s\S]*?Unavailable[\s\S]*?observe-mode records do not exist/)
    assert.match(g, /data-testid="pilot-caught"[\s\S]*?Unavailable[\s\S]*?detector counts are not recorded/)
    assert.match(g, /None recorded in this period/)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
