import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { PIPELINE_RANGES, DEFAULT_PIPELINE_RANGE, pipelineUrls, pipelineView, nounOf } from './pipelineScope.js'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))

test('urls carry the scope and the range, and the click-through adds the stage', () => {
  const run = { base: '/api/scope/pipeline', params: { run: 'r1' } }
  assert.equal(pipelineUrls(run, '7d').graph, '/api/scope/pipeline-graph?run=r1&range=7d')
  assert.equal(pipelineUrls(run, '', 'dedup').fired, '/api/scope/pipeline-fired?run=r1&range=all&component=dedup')
  const agent = { base: '/api/w/ws_a/agent-registry/planner/pipeline', params: { application: 'app_1' } }
  assert.equal(pipelineUrls(agent, 'all').graph, '/api/w/ws_a/agent-registry/planner/pipeline-graph?application=app_1&range=all')
  const noScope = pipelineUrls({ base: '/x', params: { application: '' } }, '24h')
  assert.equal(noScope.graph, '/x-graph?range=24h', 'an empty parameter is left out')
})

test('the ranges are a fixed set and the default is the whole life', () => {
  assert.deepEqual(PIPELINE_RANGES.map(([id]) => id), ['24h', '7d', '30d', 'all'])
  assert.equal(DEFAULT_PIPELINE_RANGE, 'all')
  assert.equal(nounOf('session'), 'Session ID')
  assert.equal(nounOf('weird'), 'scope')
})

test('the state is honest: no runs, nothing traced in the range, or a graph', () => {
  assert.equal(pipelineView(null, 'session').reason, 'no pipeline data for this Session ID')
  const none = pipelineView({ scope: { state: 'empty', reason: 'no pipeline data for this scope: it has no runs in the selected range' }, graph: null, range: 'all' }, 'agent')
  assert.equal(none.state, 'empty')
  assert.equal(none.reason, 'no pipeline data for this agent')
  const quiet = pipelineView({ scope: { state: 'ok' }, range: '24h', graph: { requests: 0, nodes: [] } }, 'run')
  assert.equal(quiet.state, 'empty')
  assert.equal(quiet.reason, 'no pipeline data for this run in the selected range')
  const ok = pipelineView({ scope: { state: 'ok', truncated: true, runs: 900 }, range: 'all', graph: { requests: 4, nodes: [{ id: 'dedup' }] } }, 'session')
  assert.equal(ok.state, 'ok')
  assert.equal(ok.requests, 4)
  assert.equal(ok.nodes.length, 1)
  assert.match(ok.note, /900 in this Session ID/)
})

async function render(body) {
  const dir = mkdtempSync(join(tmpdir(), 'cc-pipeline-'))
  try {
    const component = JSON.stringify(join(DASH, 'src/components/PipelineGraphCard.jsx').replaceAll('\\', '/'))
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import ScopedPipelineGraph, { PipelineGraphCard, PipelineScopeStatus } from ${component}
import { pipelineView } from ${JSON.stringify(join(DASH, 'src/ds/pipelineScope.js').replaceAll('\\', '/'))}
const wrap = (el) => renderToStaticMarkup(<MemoryRouter>{el}</MemoryRouter>)
${body}
`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'),
      platform: 'node', format: 'cjs', logLevel: 'error', nodePaths: [join(DASH, 'node_modules')], jsx: 'automatic',
      loader: { '.wasm': 'binary' }, external: ['*.wasm'] })
    return JSON.parse(execFileSync(process.execPath, [join(dir, 'out.cjs')], { encoding: 'utf8' }).trim())
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
}

test('a failed read shows the reason and Retry; an empty scope says so; a loading scope says loading', async () => {
  const out = await render(`
const picker = <span>picker</span>
const status = (o) => wrap(PipelineScopeStatus({ kind: 'session', picker, retry() {}, hasData: false, view: pipelineView(null, 'session'), ...o }))
console.log(JSON.stringify({
  error: status({ error: 'run query failed' }),
  empty: status({}),
  loading: status({ loading: true }),
  drawable: PipelineScopeStatus({ kind: 'run', picker, retry() {}, hasData: true, view: { state: 'ok' } }),
}))`)
  assert.match(out.error, /Could not load the pipeline graph: run query failed/)
  assert.match(out.error, /data-testid="scoped-pipeline-retry"/)
  assert.match(out.error, /Pipeline of this Session ID/)
  assert.match(out.empty, /No pipeline data for this Session ID\./)
  assert.match(out.loading, /Loading the pipeline graph/)
  assert.equal(out.drawable, null)
})

test('the card is the Overview card: same heading, guide and graph, with the scope title and range picker', async () => {
  const out = await render(`
const nodes = [{ id: 'log_collapse', label: 'Log collapse', group: 'compress', phase: 1, active: true, requests: 3, ran: 3, fired: 2, acted: 2, errors: 0, fire_rate: 0.66, actions: { applied: 2 }, tokens_saved: 10, usd_saved: 0 }]
console.log(JSON.stringify({
  overview: wrap(<PipelineGraphCard nodes={nodes} requests={3} selected={null} onSelect={() => {}} />),
  scoped: wrap(<PipelineGraphCard title="Pipeline of this session" nodes={nodes} requests={3} selected={null} onSelect={() => {}} extra={<b>range</b>} testid="x" />),
  page: wrap(<ScopedPipelineGraph kind="run" spec={{ base: '/api/scope/pipeline', params: { run: 'r' } }} load={() => new Promise(() => {})} />),
}))`)
  assert.match(out.overview, /Pipeline across runs · 3 requests · click a component to see where it acted/)
  assert.match(out.scoped, /Pipeline of this session · 3 requests · click a component/)
  assert.match(out.scoped, /How to read the graph/)
  assert.match(out.scoped, /<b>range<\/b>/)
  for (const html of [out.overview, out.scoped]) assert.match(html, /Which pipeline stage acts or fails\?/)
  assert.match(out.page, /Pipeline of this run/)
  assert.match(out.page, /<select/)
  for (const label of ['Last 24 hours', 'Last 7 days', 'Last 30 days', 'Whole life']) assert.match(out.page, new RegExp(label))
})
