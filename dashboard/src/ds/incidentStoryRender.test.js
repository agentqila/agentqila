// Render test of the Incidents hub's Why/Do per tab and the incident detail's run path and story (plan 2026-11-08 slice S7).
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

test('Incidents: Why/Do per tab; the detail traces the flagged run to its root', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-incstory-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
import IncidentsHub from ${P('pages', 'hubs', 'IncidentsHub.jsx')}
import IncidentPage from ${P('pages', 'run', 'IncidentPage.jsx')}
import IncidentStory from ${P('components', 'run', 'IncidentStory.jsx')}
const hub = (path) => renderToString(<MemoryRouter initialEntries={[path]}><Routes><Route path="*" element={<IncidentsHub />} /></Routes></MemoryRouter>)
const detail = (path) => renderToString(<MemoryRouter initialEntries={[path]}><Routes><Route path="/incidents/:incidentId" element={<IncidentPage />} /><Route path="/w/:ws/incidents/:incidentId" element={<IncidentPage />} /></Routes></MemoryRouter>)
const runs = { '${ROOT}': { id: '${ROOT}', session_id: 's1' } }
const data = { run: { run_id: '${RUN}', parent_run_id: '${ROOT}', session_id: 's1', status: 'blocked', total_cost_usd: 0.5, duration_s: 30 }, children: [] }
const story = (path) => renderToString(<MemoryRouter initialEntries={[path]}><IncidentStory runId="${RUN}" data={data} runs={runs} /></MemoryRouter>)
console.log('@@' + JSON.stringify({ open: hub('/incidents'), feed: hub('/incidents/feed'), detail: detail('/incidents/INC-1?run=${RUN}'), detailWs: detail('/w/ws1/incidents/INC-1?run=${RUN}'), story: story('/incidents/INC-1'), storyWs: story('/w/ws1/incidents/INC-1') }))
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
    for (const k of ['open', 'feed', 'detail']) assert.equal((h[k].match(/data-testid="why-do"/g) || []).length, 1, k)
    assert.ok(h.open.includes('Pick a run to review') && h.feed.includes('Review a flagged run as an incident'))
    assert.ok(h.detail.includes('href="/runs/11111111-1111-4111-8111-111111111111?tab=warnings"') && h.detail.includes('Open the flagged run'))
    assert.ok(h.detailWs.includes('href="/w/ws1/runs/11111111-1111-4111-8111-111111111111"'), 'the flagged-run link keeps the workspace prefix')
    assert.ok(h.detail.includes('One incident: the flagged run'))
    assert.ok(h.story.includes('data-testid="run-path"') && h.story.includes('href="/runs/22222222-1111-4111-8111-111111111111"'))
    assert.ok(h.story.includes('Flagged run: blocked in 30s, $0.50; 0 sub-agents; root: 22222222'))
    assert.ok(h.storyWs.includes('href="/w/ws1/runs/22222222-1111-4111-8111-111111111111"'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
