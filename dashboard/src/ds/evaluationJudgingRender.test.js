// Render test of the agentic rows (the Quality score card body): value, n, basis badge, No data with reason, evidence link.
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

test('rows show value, n and a basis badge; an empty figure says No data and why; each links to its evidence', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-agentic-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { AgenticList } from ${P('components', 'ds', 'AgenticRows.jsx')}
const body = { metrics: [
  { metric: 'tool_success', label: 'Tool success', value: 0.9, n: 40, basis: 'mechanical', source: 'cc_spans', reason: '' },
  { metric: 'no_rework', label: 'No rework loops', value: 0.97, n: 120, basis: 'heuristic', source: 'q', reason: '' },
  { metric: 'plan_adherence', label: 'Plan adherence', value: null, n: 0, basis: 'judged', source: 's', reason: 'judging is in metadata mode: no session content is judged' },
  { metric: 'task_completion', label: 'Task completion', value: 0.8, n: 4, basis: 'judged', source: 's', reason: '' },
] }
console.log('@@' + JSON.stringify({ html: renderToString(<MemoryRouter><AgenticList body={body} /></MemoryRouter>) }))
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
    const { html } = JSON.parse(raw.split('\n').find(l => l.startsWith('@@')).slice(2))
    assert.match(html, /90%/); assert.match(html, /n=40/); assert.match(html, />mechanical</); assert.match(html, />heuristic</); assert.match(html, />judged</)
    assert.match(html, /No data/); assert.match(html, /n=0/); assert.match(html, /judging is in metadata mode/)
    assert.match(html, /href="\/runs"/); assert.match(html, /href="\/quality\/results#eval-production"/)
    assert.doesNotMatch(html, /NaN|undefined/)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
