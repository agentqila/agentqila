// Render test of the Runs hub story strip (components/run/RunsStory.jsx, plan 2026-11-08 slice S2).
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
const A = '11111111-1111-4111-8111-111111111111'
const B = '22222222-1111-4111-8111-111111111111'

test('Runs story: tab headline, why, one action that opens the run (workspace-prefixed), honest states', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-runsstory-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import RunsStory from ${P('components', 'run', 'RunsStory.jsx')}
const data = { runs: [{ run_id: '${A}', client: 'claude-code', started_at: '2026-11-09T09:01:00Z', guard_blocks: 1 }, { run_id: '${B}', started_at: '2026-11-09T09:05:00Z', subagents: 2 }] }
const at = (path, tab, r) => renderToString(<MemoryRouter initialEntries={[path]}><RunsStory tab={tab} r={r} base={path.startsWith('/w/') ? '/w/ws1/runs' : '/runs'} /></MemoryRouter>)
console.log('@@' + JSON.stringify({
  list: at('/runs', 'list', { data, loading: false }), listWs: at('/w/ws1/runs', 'list', { data, loading: false }),
  heat: at('/runs/heatmap', 'heatmap', { data, loading: false }), topo: at('/runs/topology', 'topology', { data, loading: false }),
  lineage: at('/runs/lineage', 'lineage', { data, loading: false }), empty: at('/runs', 'list', { data: { runs: [] }, loading: false }),
  loading: at('/runs', 'list', { data: null, loading: true }),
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
    assert.ok(h.list.includes('data-testid="runs-headline"') && h.list.includes('1 of 2 runs in the last 24 hours had a warning or a guard stop; 1 in claude-code.'))
    assert.ok(h.list.includes('data-testid="why-do"') && h.list.includes('Every piece of agent work as a list'))
    assert.ok(h.list.includes(`href="/runs/${A}"`) && h.list.includes('Open the worst run'))
    assert.ok(h.listWs.includes(`href="/w/ws1/runs/${A}"`) && !h.listWs.includes(`href="/runs/${A}"`))
    assert.ok(/Busiest hour \d\d:00: 2 runs, 1 with a warning or a guard stop\./.test(h.heat) && h.heat.includes(`href="/runs?ids=${A}%2C${B}"`))
    assert.ok(h.topo.includes('most delegated: 2 sub-agents') && h.topo.includes(`href="/runs/${B}?tab=agents&amp;view=graph"`))
    assert.ok(h.lineage.includes(`href="/runs/lineage?run=${A}"`) && h.lineage.includes('Open the lineage of the newest run'))
    assert.ok(h.empty.includes('No run started in the last 24 hours.') && h.empty.includes('No action needed'))
    assert.ok(h.loading.includes('Reading the last 24 hours of runs'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
