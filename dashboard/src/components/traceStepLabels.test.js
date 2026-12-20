// Steps written by the span SDK: the `app` component renders with its own label (and an external call's tokens are
// shown as "in", never as a saving) in the trace viewer's step table.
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

test('step table: app and llm_ext steps render with their own labels', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-steps-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { StepTable } from ${P('pages', 'ExecutionTrace.jsx')}
import TraceFlowGraph, { FLOW_COMPONENTS } from ${P('components', 'TraceFlowGraph.jsx')}
const steps = [
  { seq: 1, component: 'app', action: 'applied', decision: 'load_order', tokens_before: 0, tokens_after: 0, duration_ms: 12.5, detail: {} },
  { seq: 2, component: 'llm_ext', action: 'error', decision: 'rank (error: ValueError)', tokens_before: 120, tokens_after: 120, duration_ms: 250, detail: {} },
]
const table = renderToString(<StepTable steps={steps} openSeq={null} setOpenSeq={() => {}} selected={null} onSelect={() => {}} />)
const flow = renderToString(<TraceFlowGraph mode="request" nodes={[]} steps={steps} />)
console.log('@@' + JSON.stringify({ table, flow: flow.length > 0, ids: FLOW_COMPONENTS.map((c) => c.id) }))
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'out.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const { table, flow, ids } = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    assert.ok(table.includes('>App step<'), 'the app component has its own label')
    assert.ok(table.includes('>External LLM call<'))
    assert.ok(table.includes('120 in') && !table.includes('120 → 120'), 'external tokens are inputs, not a saving')
    assert.ok(flow, 'the flow graph renders with steps of components it does not draw')
    assert.ok(ids.includes('app') && ids.includes('llm_ext'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
