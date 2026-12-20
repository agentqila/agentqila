// The Runs page shows its charts again: the pipeline across runs (no pipeline: it is drawn on each run) and LLM spend, path split and trends as folded
// sections with a headline number. Server-rendered with esbuild like overviewLayout.test.js; the view-level switcher stays mounted.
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
const p = (...a) => JSON.stringify(join(DASH, 'src', ...a).split(String.fromCharCode(92)).join('/'))

const ENTRY = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import RunsCharts from ${p('components', 'ds', 'RunsCharts.jsx')}
import Runs from ${p('pages', 'Runs.jsx')}
const R = (el) => renderToString(<MemoryRouter>{el}</MemoryRouter>)
console.log('@@' + JSON.stringify({ charts: R(<RunsCharts win="7d" />), chartsClient: R(<RunsCharts win="7d" client="codex" />), page: R(<Runs />) }))
`

let out
test('render the Runs charts', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-runs-charts-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), ENTRY)
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/runs', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'], maxBuffer: 1 << 26 })
    out = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2).replace(/<!-- -->/g, ''))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
  assert.ok(out.charts)
})

test('the Runs page has no pipeline across runs (it lives on each run); spend, path split and trends are folded sections', () => {
  const h = out.charts
  assert.match(h, /data-testid="runs-charts"/)
  assert.doesNotMatch(h, /Pipeline across runs/); assert.doesNotMatch(h, /runs-chart-pipeline/)
  for (const id of ['runs-chart-spend', 'runs-chart-trends']) {
    assert.match(h, new RegExp(`data-testid="${id}"[^>]*data-open="false"|data-open="false"[^>]*data-testid="${id}"`), `${id} folded`)
  }
  assert.match(h, /LLM spend/); assert.match(h, /Trends/); assert.match(h, /data-testid="runs-chart-paths"/)
})

test('the Runs page mounts the charts and keeps the view-level switcher', () => {
  assert.match(out.page, /data-testid="runs-charts"/)
  assert.doesNotMatch(out.page, /Pipeline across runs/)
  const src = readFileSync(join(DASH, 'src', 'pages', 'Runs.jsx'), 'utf8')
  assert.match(src, /<ViewLevelSwitcher page="runs" \/>/); assert.match(src, /<RunsCharts win=\{win\} client=\{client\} \/>/)
})

test('the Runs client filter reaches the charts: a scope note says which figures follow it, none without a client', () => {
  assert.match(out.chartsClient, /data-testid="runs-charts-scope"/)
  assert.match(out.chartsClient, /LLM spend follows it/)
  assert.match(out.chartsClient, /show all clients/)
  assert.doesNotMatch(out.charts, /runs-charts-scope/)
  const src = readFileSync(join(DASH, 'src', 'components', 'ds', 'RunsCharts.jsx'), 'utf8')
  assert.match(src, /<LlmSpendPanel refreshKey=\{tick\} follow=\{client \? \[client\] : undefined\} \/>/)
})
