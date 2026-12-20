// Render test of the trend card: the breach card (line, floor, n bars, badge, alert state, evidence links) and the
// not-enough-data and empty cards. Server-side render of the real component, no browser.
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

test('trend cards: breach with alert, not enough data, and an empty window', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-qtrend-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { TrendCard } from ${P('components', 'ds', 'QualityTrends.jsx')}
const pt = (d, v, n) => ({ t: '2026-11-' + d + 'T00:00:00Z', value: v, n, basis: 'mechanical', low_n: n > 0 && n < 30, partial: false })
const breach = { metric: 'tool_success', agent: '', points: [pt('10', 0.95, 80), pt('11', 0.93, 75), pt('12', null, 0), pt('13', 0.7, 64), pt('14', 0.68, 12)],
  threshold: { enabled: true, floor: 0.9, margin: 0.1, min_n: 30, source: 'workspace' },
  decision: { decision: 'breach', alert: true, explanation: 'Tool success is 0.68 over the last 7d (n=64), below the 0.90 floor.' },
  alert: { state: 'open' }, links: { trend: '/quality/results?metric=tool_success', failing_runs: '/runs?status=failed' } }
const few = { ...breach, points: [pt('14', 0.5, 6)], decision: { decision: 'not_enough_data', alert: false, explanation: 'Tool success: not enough data in the last 7d (n=6, at least 30 needed).' }, alert: { state: 'none' } }
const none = { ...breach, points: [pt('13', null, 0)], decision: null, threshold: { enabled: false }, alert: null, reason: 'no observation of this metric in this window' }
const item = { metric: 'tool_success', label: 'Tool success' }
const to = (p) => p
const R = (t) => renderToString(<MemoryRouter><TrendCard item={item} trend={t} to={to} /></MemoryRouter>)
console.log('@@' + JSON.stringify({ breach: R(breach), few: R(few), none: R(none) }))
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
    assert.ok(h.breach.includes('Below floor') && h.breach.includes('Alert open') && h.breach.includes('data-testid="trend-threshold"'))
    assert.ok(h.breach.includes('below the 0.90 floor') && h.breach.includes('See the failing runs') && h.breach.includes('href="/runs?status=failed"'))
    assert.equal((h.breach.match(/<path /g) || []).length, 2) // the gap splits the line in two
    assert.ok(!h.breach.includes('Set a threshold'))
    assert.ok(h.few.includes('Not enough data') && h.few.includes('at least 30 needed') && !h.few.includes('Alert'))
    assert.ok(h.none.includes('No threshold set') && h.none.includes('data-testid="trend-empty"') && h.none.includes('Set a threshold'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
