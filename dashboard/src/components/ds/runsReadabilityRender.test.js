// Runs list readability: the run-states panel keeps its footnote behind an info popover; the list page source keeps its test ids and groups its filters.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('Runs page source: grouped filter bar, sticky table, every test id kept, no font under 12px', () => {
  const src = readFileSync(join(DASH, 'src', 'pages', 'Runs.jsx'), 'utf8')
  for (const id of ['runs-path-filter', 'runs-outcome-filter', 'compare-pick', 'compare-bar', 'compare-go', 'compare-clear', 'runs-empty', 'run-workspace', 'run-path']) assert.ok(src.includes(id), id)
  assert.ok(src.includes('data-testid="runs-filters"') && src.includes('className="runs-table'))
  assert.ok(!/text-\[(9|10|11)px\]/.test(src))
  const css = readFileSync(join(DASH, 'src', 'styles', 'globals.css'), 'utf8')
  assert.match(css, /\.runs-table th \{ position: sticky; top: 0;/)
  assert.match(css, /\.runs-table \.num \{ font-variant-numeric: tabular-nums; text-align: right/)
})

test('filter bar: every column is a label row over one control; the Path info trigger sits in the label row', () => {
  const src = readFileSync(join(DASH, 'src', 'pages', 'Runs.jsx'), 'utf8')
  const bar = src.slice(src.indexOf('data-testid="runs-filters"'), src.indexOf('<StaleAgents'))
  const cols = bar.split('<div className="runs-f">').slice(1)
  assert.equal(cols.length, 5, 'Origin, Path, Outcome, Client, Range')
  for (const c of cols) assert.ok(/^<span className="runs-fl"/.test(c.trim().replace(/^\s+/, '')), 'a label row comes first')
  const path = cols.find((c) => c.includes('htmlFor="runs-path"'))
  const row = path.slice(0, path.indexOf('</span>\n'))
  assert.ok(row.includes('<InfoTip'), 'the (i) is in the Path label row, not under the select')
  assert.equal((bar.match(/<InfoTip/g) || []).length, 1)
  const css = readFileSync(join(DASH, 'src', 'styles', 'globals.css'), 'utf8')
  assert.match(css, /\.runs-fl \{[^}]*height: 20px/)
  assert.match(css, /\.runs-ctl \{[^}]*height: 32px/)
  assert.match(css, /\.runs-seg \{[^}]*height: 32px/)
  assert.match(css, /\.runs-check \{[^}]*height: 32px/)
})

test('run states panel: the refresh hint and the inference footnote live in the info popover', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-ops-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { OpsQueueView } from ${P('components', 'ds', 'OpsQueue.jsx')}
const html = renderToString(<MemoryRouter><OpsQueueView d={{ counts: {}, runs: [], note: 'Inferred, not observed.' }} view="all" onView={() => {}} /></MemoryRouter>)
console.log('@@' + JSON.stringify({ html }))
`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error', loader: { '.js': 'jsx', '.css': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')] })
    writeFileSync(join(dir, 'run.cjs'), `global.window = { location: { pathname: '/', search: '' }, addEventListener() {}, removeEventListener() {}, localStorage: { getItem: () => null, setItem() {} } }
global.localStorage = window.localStorage
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const { html } = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    assert.ok(html.includes('role="tooltip"') && html.includes('Refreshes every 15 seconds') && html.includes('Inferred, not observed.'))
    assert.ok(!/<span>Refreshes every 15 seconds/.test(html), 'not a loose line any more')
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
