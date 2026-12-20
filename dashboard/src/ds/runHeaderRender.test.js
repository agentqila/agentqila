// Render test of the run page header (components/run/RunStoryHeader.jsx): the run path with the root run one click
// away, the header entities as EntityLinks (parent, session, client, model), the PageStory headline per tab and WhyDo.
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
const ROOT = '11111111-1111-4111-8111-111111111111'
const MID = '22222222-1111-4111-8111-111111111111'
const LEAF = '33333333-1111-4111-8111-111111111111'

test('run header: trail root first, entity links, story per tab, why/do', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-runhdr-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import RunStoryHeader from ${P('components', 'run', 'RunStoryHeader.jsx')}
const runs = {
  '${ROOT}': { id: '${ROOT}', session_id: 'sess-1' },
  '${MID}': { id: '${MID}', parent_run_id: '${ROOT}', session_id: 'sess-1' },
  '${LEAF}': { id: '${LEAF}', parent_run_id: '${MID}', session_id: 'sess-1' },
}
const run = { run_id: '${LEAF}', parent_run_id: '${MID}', session_id: 'sess-1', client: 'claude-code', model: 'claude-opus', total_cost_usd: 2, duration_s: 60, status: 'completed' }
const data = { run, children: [] }
const at = (path, tab, r = runs) => renderToString(<MemoryRouter initialEntries={[path]}><RunStoryHeader runId="${LEAF}" data={data} tab={tab} runs={r} canWrite={false} /></MemoryRouter>)
console.log('@@' + JSON.stringify({ overview: at('/runs/${LEAF}', 'overview'), ws: at('/w/ws1/runs/${LEAF}', 'trace'), loading: renderToString(<MemoryRouter><RunStoryHeader runId="${LEAF}" data={null} tab="overview" runs={{}} /></MemoryRouter>) }))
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
    const o = h.overview
    assert.ok(o.includes('data-testid="run-path"'))
    // root run first in the trail and a link (one click from here)
    const trail = o.slice(o.indexOf('data-testid="run-path"'))
    assert.ok(trail.indexOf(`href="/runs/${ROOT}"`) > 0 && trail.indexOf(`href="/runs/${ROOT}"`) < trail.indexOf(`/runs/${MID}`))
    assert.ok(trail.includes('aria-current="page"'))
    assert.ok(o.includes(`href="/runs/${MID}"`), 'parent as EntityLink')
    assert.ok(o.includes('href="/runs/topology?session=sess-1"'), 'session link')
    assert.ok(o.includes('href="/runs?client=claude-code"'), 'client link')
    assert.ok(o.includes('data-kind="model"'), 'model entity')
    assert.ok(o.includes('data-testid="page-story"') && o.includes('Completed in 1m 0s, $2.00') && o.includes('root: 11111111'))
    assert.ok(o.includes('data-testid="why-do"') && o.includes('Needs write privilege'))
    assert.ok(h.ws.includes(`href="/w/ws1/runs/${ROOT}"`) && h.ws.includes('href="/w/ws1/runs?client=claude-code"'))
    assert.ok(h.ws.includes('data-tab="trace"'))
    assert.ok(h.loading.includes('Loading...'))
    // owner ruling 2026-11-09: the strip is the "run path"; "lineage" is reserved for the data-provenance Lineage tab
    const strip = o.slice(o.indexOf('data-testid="run-story"'))
    const visible = strip.replace(/<[^>]*>/g, ' ')
    assert.doesNotMatch(visible, /lineage trail/i)
    assert.doesNotMatch(strip, /lineage-trail|LineageTrail/)
    assert.ok(strip.includes('aria-label="Run path"'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
