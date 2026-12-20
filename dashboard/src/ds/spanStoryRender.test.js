// Render test of the Connect / Debug Why/Do per tab and the span page's run path and story (plan 2026-11-08 slice S8).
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
const RUN = '11111111-1111-4111-8111-111111111111'
const ROOT = '22222222-1111-4111-8111-111111111111'

test('Connect and Debug: Why/Do per tab; a span reaches its root run in one click', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-spanstory-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
import ConnectHub from ${P('pages', 'hubs', 'ConnectHub.jsx')}
import DebugHub from ${P('pages', 'hubs', 'DebugHub.jsx')}
import SpanStory from ${P('components', 'run', 'SpanStory.jsx')}
import { useStore } from ${P('store.js')}
Object.assign(useStore.getInitialState(), { user: { role: 'viewer' }, catalogContext: { role: 'viewer', mode: 'local' } })
const hub = (H, path) => renderToString(<MemoryRouter initialEntries={[path]}><Routes><Route path="*" element={<H />} /></Routes></MemoryRouter>)
const runs = { '${ROOT}': { id: '${ROOT}' }, '${RUN}': { id: '${RUN}', parent_run_id: '${ROOT}' } }
const span = { name: 'Read', duration_ms: 1500 }
const story = (path, run) => renderToString(<MemoryRouter initialEntries={[path]}><SpanStory spanId="sp9" span={span} runId={run} runs={runs} /></MemoryRouter>)
console.log('@@' + JSON.stringify({ connect: hub(ConnectHub, '/connect'), sources: hub(ConnectHub, '/connect/sources'), setup: hub(DebugHub, '/debug/setup'),
  span: story('/span/sp9?run=${RUN}', '${RUN}'), spanWs: story('/w/ws1/span/sp9?run=${RUN}', '${RUN}'), spanNoRun: story('/span/sp9', '') }))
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
    for (const k of ['connect', 'sources', 'setup']) assert.equal((h[k].match(/data-testid="why-do"/g) || []).length, 1, k)
    assert.ok(h.connect.includes('href="/connect/sources"') && h.sources.includes('Open the runs that arrived'))
    assert.ok(h.setup.includes('Step through a held request') && h.setup.includes('Needs write privilege'))
    // the root run is one click from the span: the run path's first run link is the root
    const trail = h.span.slice(h.span.indexOf('data-testid="run-path"'))
    assert.ok(trail.indexOf(`href="/runs/${ROOT}"`) > 0 && trail.indexOf(`href="/runs/${ROOT}"`) < trail.indexOf(`/runs/${RUN}`))
    assert.ok(h.span.includes('Read took 1.5s in run 11111111.') && h.span.includes('Open the root run'))
    assert.ok(h.spanWs.includes(`href="/w/ws1/runs/${ROOT}"`))
    assert.ok(!h.spanNoRun.includes('run-path') && h.spanNoRun.includes('its run is not known on this page'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
