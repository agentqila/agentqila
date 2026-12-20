// Render test of the span's run chip: "Run <8 chars>" linking to the run page with the full id in the title and a copy button,
// "No run" muted when the span has none; the run's trace rows show it only for a span of another run.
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
const PAGE = '11111111-1111-4111-8111-111111111111'
const OTHER = '33333333-3333-4333-8333-333333333333'

test('span run chip: link, short id, full id title, copy, No run; trace rows show other runs only', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-spanrun-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import SpanRunChip from ${P('components', 'ds', 'SpanRunChip.jsx')}
import RunSpansTab from ${P('components', 'run', 'RunSpansTab.jsx')}
import { traceBody } from ${P('ds', 'traceView.fixtures.js')}
const r = (el) => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const body = traceBody()
body.spans = body.spans.map((s) => (s.id === 's1' ? { ...s, run_id: '${OTHER}' } : s.id === 's2' ? { ...s, run_id: '${PAGE}' } : { ...s, run_id: null }))
console.log('@@' + JSON.stringify({
  chip: r(<SpanRunChip runId="${OTHER}" copy />),
  none: r(<SpanRunChip runId={null} copy />),
  rows: r(<RunSpansTab runId="${PAGE}" initial={body} />),
}))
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
    for (const k of Object.keys(h)) h[k] = h[k].replace(/<!-- -->/g, '')
    assert.ok(h.chip.includes('data-testid="span-run-id"') && h.chip.includes(`data-run="${OTHER}"`))
    assert.ok(h.chip.includes(`href="/runs/${OTHER}"`) && h.chip.includes('Run 33333333') && h.chip.includes(`title="${OTHER}"`))
    assert.ok(h.chip.includes('aria-label="Copy run id"'))
    assert.ok(h.none.includes('No run') && h.none.includes('text-gray-500') && !h.none.includes('href') && !h.none.includes('Copy'))
    // rows: s1 (other run) and the two null-run rows show a chip; s2 (the page's own run) none
    const chips = h.rows.match(/data-testid="span-run-id"/g) || []
    assert.equal(chips.length, 3)
    assert.ok(h.rows.includes('Run 33333333') && h.rows.includes('No run') && !h.rows.includes('Run 11111111'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
