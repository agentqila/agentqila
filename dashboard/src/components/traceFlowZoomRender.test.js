// The pipeline flow graph's zoom toolbar: roles, names, the 100% reset, the hint line, and the pan-ready scroll container.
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

test('flow graph: zoom toolbar ARIA, hint, scroll container; toolbar can be hidden', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-zoom-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import TraceFlowGraph from ${P('components', 'TraceFlowGraph.jsx')}
const on = renderToString(<TraceFlowGraph mode="window" nodes={[]} />)
const off = renderToString(<TraceFlowGraph mode="window" nodes={[]} toolbar={false} />)
const low = renderToString(<TraceFlowGraph mode="window" nodes={[]} defaultZoom={0.4} />)
console.log('@@' + JSON.stringify({ on, off, low }))
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'out.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const { on, off, low } = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    assert.ok(on.includes('role="toolbar"') && on.includes('data-testid="tfg-zoombar"'))
    for (const n of ['Zoom out', 'Zoom in', 'Fit to width', 'Reset zoom']) assert.ok(on.includes(`aria-label="${n}"`), n)
    assert.ok(on.includes('100%'), 'the baseline reads 100%')
    assert.ok(on.includes('Drag to move') && on.includes('Ctrl+scroll to zoom'))
    assert.ok(on.includes('tabindex="0"') && on.includes('class="tfg-scroll'))
    assert.match(low, />40(<!-- -->)?%</, 'the pipeline default shows 40% in the toolbar')
    assert.doesNotMatch(on, />40(<!-- -->)?%</, 'a graph without a default is not at 40%')
    assert.ok(!off.includes('tfg-zoombar') && !off.includes('tfg-hint'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

test('only the pipeline overview opens at 40%; the run-trace graphs keep their own default; a saved zoom wins', async () => {
  const { readFileSync } = await import('node:fs')
  const rd = (...p) => readFileSync(join(DASH, 'src', ...p), 'utf8')
  assert.match(rd('components', 'PipelineGraphCard.jsx'), /defaultZoom=\{PIPELINE_DEFAULT_ZOOM\}/)
  for (const f of [['components', 'run', 'RunTraceTab.jsx'], ['pages', 'ExecutionTrace.jsx'], ['pages', 'RunsCompare.jsx']]) assert.ok(!rd(...f).includes('defaultZoom'), f.join('/'))
  assert.match(rd('components', 'TraceFlowGraph.jsx'), /saved != null \? saved : \(defaultZoom != null/)
})
