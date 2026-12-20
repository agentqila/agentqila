// The Runs operations queue (GET /api/runs/ops): URL, view tabs, rows, and a render test of the queue and the state chip
// (react-dom/server over an esbuild bundle, like stuckAlerts.test.js). Honest: states come from the route, unknown stays
// unknown, no number is invented.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { opsUrl, cleanView, viewTabs, opsRows } from './runState.js'

const R1 = 'aaaaaaaa-0000-0000-0000-000000000001'
const R2 = 'bbbbbbbb-0000-0000-0000-000000000002'
const D = {
  view: 'stalled', counts: { 'needs-me': 1, waiting: 0, stalled: 1, all: 3 }, truncated: false, note: 'a quiet signal, not a verdict',
  rows: [{ run_id: R1, state: 'possibly_stalled', cause: 'tool_over_limit', basis: 'inferred', confidence: 'low', age_s: 840,
    since_ms: 1, threshold: { value_s: 600, rule: 'tool_min' }, severity: 'warn', missing: ['heartbeat'], client: 'claude-code', client_label: 'Claude Code' }],
}

test('url and view', () => {
  assert.equal(opsUrl('stalled'), '/api/runs/ops?view=stalled')
  assert.equal(opsUrl('bogus', 'codex'), '/api/runs/ops?view=all&clients=codex')
  assert.equal(cleanView('needs-me'), 'needs-me')
  assert.equal(cleanView(null), 'needs-me')
})

test('tabs carry the route counts, and none is invented before an answer', () => {
  const t = viewTabs(D, 'stalled')
  assert.deepEqual(t.map((x) => [x.id, x.count, x.current]), [['needs-me', 1, false], ['waiting', 0, false], ['stalled', 1, true], ['all', 3, false]])
  assert.deepEqual(viewTabs(null, 'all').map((x) => x.count), [null, null, null, null])
})

test('rows', () => {
  const r = opsRows(D)
  assert.equal(r.length, 1)
  assert.equal(r[0].runId, R1)
  assert.equal(r[0].model.label, 'Possibly stalled')
  assert.equal(r[0].client, 'Claude Code')
  assert.deepEqual(opsRows({ rows: 'x' }), [])
  assert.deepEqual(opsRows(null), [])
})

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const p = (...a) => JSON.stringify(join(DASH, 'src', ...a).split(String.fromCharCode(92)).join('/'))
const ENTRY = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { OpsQueueView } from ${p('components', 'ds', 'OpsQueue.jsx')}
import RunStateChip from ${p('components', 'ds', 'RunStateChip.jsx')}
const R = (el) => renderToString(<MemoryRouter initialEntries={['/w/ws_fin/runs']}>{el}</MemoryRouter>)
const D = ${JSON.stringify(D)}
const out = {
  list: R(<OpsQueueView d={D} view="stalled" onView={() => {}} />),
  empty: R(<OpsQueueView d={{ ...D, rows: [], counts: { 'needs-me': 0, waiting: 0, stalled: 0, all: 0 } }} view="needs-me" onView={() => {}} />),
  loading: R(<OpsQueueView d={null} view="needs-me" onView={() => {}} />),
  failed: R(<OpsQueueView d={null} failed view="needs-me" onView={() => {}} />),
  unknown: R(<RunStateChip row={{ run_id: '${R2}', state: 'unknown', missing: ['heartbeat', 'wait_events'] }} />),
}
console.log('@@' + JSON.stringify(out))
`

test('render the queue and the chip', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-ops-'))
  let out
  try {
    writeFileSync(join(dir, 'entry.jsx'), ENTRY)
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
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'], maxBuffer: 1 << 26 })
    out = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2).replace(/<!-- -->/g, ''))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
  const h = out.list
  assert.ok(h.includes('data-testid="ops-queue"') && h.includes('data-testid="run-state-chip"') && h.includes('Possibly stalled'))
  assert.ok(h.includes('expected &lt;= 10 min (rule: tool_min)') && h.includes('inferred') && h.includes('Claude Code'))
  assert.ok(h.includes('data-testid="entity-link"') && h.includes(R1.slice(0, 8)))
  assert.ok(h.includes('aria-pressed="true"'), 'the current view is marked')
  assert.ok(h.includes('not a verdict'))
  assert.ok(/<button[^>]*aria-expanded="false"[^>]*>Actions/.test(h), 'each row opens its actions')
  assert.ok(h.includes(`aria-controls="ops-actions-${R1}"`) && h.includes(`aria-label="Actions for ${R1.slice(0, 8)}"`))
  assert.ok(!/undefined|NaN|\bnull\b/.test(h))
  assert.ok(out.empty.includes('data-testid="ops-queue-empty"') && out.empty.includes('No run needs you'))
  assert.ok(out.loading.includes('Loading run states'))
  assert.ok(out.failed.includes('Run states could not be read'))
  assert.ok(out.unknown.includes('Unknown') && out.unknown.includes('no state evidence') && !/\d+ min/.test(out.unknown))
  assert.ok(!/text-\[(9|10|11)px\]/.test(h + out.unknown), 'no tiny text')
})
