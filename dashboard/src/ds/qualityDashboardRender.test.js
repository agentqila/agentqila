// Render test of Quality > Dashboard (plan 2026-11-12): tiles with trust labels, empty and error lines, the hub's groups and default,
// and PageTabs without groups (every other hub) unchanged.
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

test('Quality dashboard renders tiles, trust labels, one-line empty/error states; groups only where asked', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-qdash-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
import { QualityDashboardView } from ${P('components', 'QualityDashboard.jsx')}
import QualityHub from ${P('pages', 'hubs', 'QualityHub.jsx')}
import OfflineEvalHub from ${P('pages', 'hubs', 'OfflineEvalHub.jsx')}
import PageTabs from ${P('components', 'ds', 'PageTabs.jsx')}
import { useStore } from ${P('store.js')}
Object.assign(useStore.getInitialState(), { user: null, catalogContext: { role: 'admin', mode: 'local' } })
const R = (path, el) => renderToString(<MemoryRouter initialEntries={[path]}><Routes><Route path="*" element={el} /></Routes></MemoryRouter>)
const ok = (data) => ({ data, error: '', loading: false })
const EV = { scored: 40, calls: 50, coverage_pct: 80, avg_score: 0.8 }
const REL = { requests: 100, failed: 2, ok_pct: 98, error_pct: 2 }
const TR = { points: [{ t: 1, n: 5, value: 0.7 }, { t: 2, n: 5, value: 0.9 }] }
const OV = { status: 200, loading: false, data: { datasets: { count: 1 }, calibration: { groups: [{ judge_model: 'm', metric: 'x', rubric_version: 1, n: 3, status: 'too_few_labels' }] } } }
const v = (loads, overview) => R('/quality', <QualityDashboardView base="/quality" loads={loads} overview={overview} />)
const plainTabs = [{ id: 'a', label: 'A', element: <p>A body</p>, capability: [] }, { id: 'b', label: 'B', element: <p>B</p>, capability: [] }]
const out = {
  ready: v({ ev: ok(EV), al: ok([]), tr: ok(TR), rel: { ...ok(REL), refreshError: 'x' }, err: ok(null) }, OV),
  unavail: v({ ev: ok({ ...EV, calls: 40 }), al: ok(null), tr: ok(null), rel: ok(REL), err: ok(null) }, { status: 503, loading: false, data: { error: 'needs the database' } }),
  empty: v({ ev: ok({ scored: 0, calls: 0 }), rel: ok({ requests: 0 }) }),
  error: v({ ev: { data: null, error: 'x' }, rel: { data: null, error: 'y' } }),
  hub: R('/quality', <QualityHub />),
  hubOffline: R('/offline-eval', <OfflineEvalHub />),
  hubOldOffline: R('/quality/overview', <QualityHub />),
  plain: R('/x', <PageTabs base="/x" tabs={plainTabs} mode="path" testid="plain" />),
}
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
    for (const id of ['scored', 'score', 'failures', 'drift', 'calibration']) assert.ok(h.ready.includes(`qdash-tile-${id}`), id)
    assert.ok(h.ready.includes('href="/quality"') && h.ready.includes('href="/quality/reliability"') && h.ready.includes('href="/quality/checks"'))
    for (const t of ['measured', 'partial', 'stale', 'estimated']) assert.ok(h.ready.includes(`trust-${t}`), t)
    assert.ok(h.unavail.includes('trust-unavailable'))
    assert.ok(h.empty.includes('data-testid="qdash-empty"') && h.empty.includes('No scored runs yet.') && h.empty.includes('Turn on scoring in Checks') && h.empty.includes('href="/quality/checks"'))
    assert.ok(!h.empty.includes('qdash-tile-'))
    assert.ok(h.error.includes('data-testid="qdash-error"') && h.error.includes('Open Reliability') && !h.error.includes('qdash-tile-'))
    // the hub: Dashboard is the default, groups in order, the headline's one action points at Results
    assert.ok(h.hub.includes('pagetab-body-dashboard'))
    const order = [...h.hub.matchAll(/data-testid="(pagetab-[a-z]+|pagetabs-group-[^"]+)"/g)].map((m) => m[1]).filter((x) => x !== 'pagetab-body')
    assert.deepEqual(order.slice(0, 12), ['pagetabs-group-Observed', 'pagetab-dashboard', 'pagetab-reliability', 'pagetab-checks'])
    assert.ok(!h.hub.includes('Evaluate (offline)') && !h.hub.includes('pagetab-overview') && !h.hub.includes('pagetab-setups'), 'no offline tab on Quality')
    assert.ok(!h.hub.includes('pagetab-results') && h.hub.includes('eval-production'))
    // Offline evaluation: its own page, the Evaluation front door first and the default, no group labels
    const off = [...h.hubOffline.matchAll(/data-testid="(pagetab-[a-z]+|pagetabs-group-[^"]+)"/g)].map((m) => m[1]).filter((x) => x !== 'pagetab-body')
    assert.deepEqual(off, ['pagetab-overview', 'pagetab-probes', 'pagetab-datasets', 'pagetab-review', 'pagetab-setups', 'pagetab-runs'])
    assert.ok(h.hubOffline.includes('pagetab-body-overview') && h.hubOffline.includes('offline-eval-headline'))
    // an old /quality/<offline tab> path never renders an offline body on Quality (the router redirects it before the hub mounts)
    assert.ok(!h.hubOldOffline.includes('pagetab-body-overview'))
    // no groups -> no group markup, two tab buttons as before
    assert.ok(!h.plain.includes('pagetabs-group'))
    assert.equal((h.plain.match(/role="tab"/g) || []).length, 2)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
