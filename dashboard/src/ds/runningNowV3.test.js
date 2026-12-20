// Render test (react-dom/server over an esbuild bundle, like overviewLayout.test.js) for running-now-v3: a finished-turn run is
// shown as idle (gray, 'idle since HH:MM', with the tooltip), never as a yellow 'Waiting since'; the Quiet runs strip lists exactly
// those runs with their count; elapsed is labelled 'since start' with the active time beside it; a wide-spread estimate shows no
// figure.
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
const p = (...a) => JSON.stringify(join(DASH, 'src', ...a).split(String.fromCharCode(92)).join('/'))

const ENTRY = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { RunningNowView, QuietRunsView } from ${p('components', 'ds', 'RunningNowSection.jsx')}
import { etaItems } from ${p('ds', 'runningGroups.js')}
const R = (el) => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const NOW = Date.parse('2026-11-08T12:00:00Z'), s = NOW / 1000
const R0 = '7134db3d-0000-0000-0000-000000000001'
const er = (o) => ({ run_id: R0, parent_run_id: '', client: 'claude_code', agent_type: '', name: '', activity: 'computing', state: 'estimate', p50_s: 700, p10_s: 400, p90_s: 1000, interval_shown: true, requests: 8, cost_usd: 0.5, last_activity: s - 3, started_at: s - (57 * 60 + 49) * 60, tool_in_flight: null, model: 'claude-opus-5-5', elapsed_active_s: 5400, ...o })
const kid = (i, o) => er({ run_id: 'b000000' + i + '-0000-0000-0000-000000000000', parent_run_id: R0, agent_type: 'general-purpose', name: 'Task ' + i, ...o })
const live = { counts: {}, runs: [er({}),
  kid(1, { state: 'waiting', activity: 'waiting', idle_s: 1320, last_activity: s - 1320, started_at: s - (18 * 60 + 7) * 60, elapsed_active_s: 3 * 3600 }),
  kid(2, { state: 'waiting', activity: 'waiting', idle_s: 3120, last_activity: s - 3120 }),
  kid(3, { p10_s: 60, p90_s: 3600, p50_s: 840 }),
] }
const view = { phase: 'ok', data: live, error: '', source: 'eta' }
const out = {
  list: R(<RunningNowView view={view} open onToggle={() => {}} nowMs={NOW} to={(x) => x} folds={{ [R0]: true }} />),
  strip: R(<QuietRunsView items={etaItems(live)} nowMs={NOW} to={(x) => x} />),
  none: R(<QuietRunsView items={etaItems({ runs: [er({})] })} nowMs={NOW} to={(x) => x} />),
}
console.log('@@' + JSON.stringify(out))
`

let out
test('render the running-now-v3 list and strip', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-rn3-'))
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
  assert.ok(out.list && out.strip)
})

test('rn3: a finished-turn run is idle, gray, with the tooltip; no Waiting since chip', () => {
  const h = out.list
  assert.doesNotMatch(h, /Waiting since/)
  assert.match(h, /title="No tool or model call in flight and nothing observed it is waiting on; an agent that finished its turn looks like this\."[^>]*data-testid="running-now-idle"/)
  assert.match(h, />idle since \d\d:\d\d</)
  assert.match(h, /data-testid="running-now-activity"[^>]*><span aria-hidden="true" class="[^"]*bg-gray-400[^"]*"><\/span>idle</)
  assert.match(h, /3 runs active|4 runs active: 2 computing, 2 idle/)
})

test('rn3: elapsed is labelled since start with the active time beside it', () => {
  const h = out.list
  assert.match(h, /data-testid="running-now-elapsed"[^>]*>[^<]*18 h 7 min<span[^>]*> since start<\/span>/)
  assert.match(h, /data-testid="running-now-active"[^>]*>active 3 h</)
  assert.match(h, /57 h 49 min<span[^>]*> since start/)
  assert.match(h, /whitespace-nowrap/)
})

test('rn3: a wide-spread estimate shows no figure', () => {
  assert.match(out.list, /No reliable estimate \(wide spread\)/)
  assert.doesNotMatch(out.list, /~14 min left/)
})

test('rn3: the Quiet runs strip lists exactly the idle runs with their count, in activity words', () => {
  const h = out.strip
  assert.match(h, /data-testid="quiet-runs-summary"[^>]*>2 runs with no activity for 5\+ min</)
  assert.equal([...h.matchAll(/data-testid="quiet-runs-row"/g)].length, 2)
  assert.match(h, /\/runs\/b0000001/)
  assert.doesNotMatch(h, /stuck/i)
  assert.match(out.none, />No run is quiet \(no activity for 5\+ min\)</)
})
