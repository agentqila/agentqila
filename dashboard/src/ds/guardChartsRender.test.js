// Render tests of the Safety graphs (react-dom/server over an esbuild bundle, like hubMount.test.js): every chart component
// mounts, and shows its failure, its unavailable answer or its empty window as words (never a flat zero chart); a chart with
// data carries its text alternative, its legend, its table toggle and its footer; the three mount points carry their sections.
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
const fwd = (...p) => join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/')

const DATA = `{
  kind: 'firings', range: '7d', unit: '6h', available: true, categories: ['warn', 'block', 'stop'],
  buckets: [{ t: '2026-11-08T06:00:00+00:00', n: { warn: 2, block: 1, stop: 0 }, prev: 1 }, { t: '2026-11-08T12:00:00+00:00', n: { warn: 0, block: 3, stop: 1 }, prev: 0 }],
  totals: { warn: 2, block: 4, stop: 1 }, total: 7, previous_total: 1, blocks: 5, runs: 3,
  top_rules: [{ rule_id: 'builtin.loop.block', name: 'Loop block', count: 4, warn: 0, block: 4, previous: 0, share_pct: 57.1 }],
  by_client: [{ client: 'codex', count: 7, warn: 2, block: 5, runs: 3, share_pct: 100 }],
  by_tool: [{ tool: 'Bash<script>', count: 4, refused: 2, failed: 0, by: { approved: 2, rejected_user: 0, denied_rule: 2, denied_hook: 0, failed: 0 } }],
}`

test('each chart shows failure, unavailable and empty states as words, and a ready chart carries its alternative, legend and table toggle', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-gv-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { SeriesChart, BarsChart, HealthStrip, GraphsHiddenNote } from ${JSON.stringify(fwd('components', 'guard', 'GuardCharts.jsx'))}
import GuardGraphs, { SecretsGraph, ToolGraphs } from ${JSON.stringify(fwd('components', 'guard', 'GuardCharts.jsx'))}
const DATA = ${DATA}
const R = (el) => renderToString(<MemoryRouter initialEntries={['/guard']}>{el}</MemoryRouter>)
const out = {}
const states = { error: { loading: false, error: 'HTTP 500', data: null }, unavailable: { loading: false, error: '', data: { available: false, timed_out: true, reason: 'this read took longer than the dashboard allows (10 s)', buckets: [], total: 0 } },
  empty: { loading: false, error: '', data: { ...DATA, total: 0, previous_total: 0, totals: {}, top_rules: [], by_client: [], by_tool: [] } }, ready: { loading: false, error: '', data: DATA }, loading: { loading: true, error: '', data: null } }
for (const [name, load] of Object.entries(states)) {
  for (const kind of ['firings', 'tools', 'secrets', 'loops']) out[kind + '|' + name] = R(<SeriesChart kind={kind} load={load} range="7d" filtered={false} />)
  for (const kind of ['rules', 'clients', 'toolsBy']) out[kind + '|' + name] = R(<BarsChart kind={kind} load={load} range="7d" filtered={name === 'empty'} />)
  out['health|' + name] = R(<HealthStrip firings={load} tools={load} range="7d" />)
}
out.hidden = R(<GraphsHiddenNote />)
out.guard = R(<GuardGraphs />)
out.guardScoped = R(<GuardGraphs scoped />)
out.secrets = R(<SecretsGraph />)
out.tools = R(<ToolGraphs />)
console.log('@@' + JSON.stringify(out))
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
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    const has = (k, ...xs) => xs.forEach(x => assert.ok(h[k].includes(x), `${k} should show ${x}`))
    const not = (k, ...xs) => xs.forEach(x => assert.ok(!h[k].includes(x), `${k} should not show ${x}`))
    for (const kind of ['firings', 'tools', 'secrets', 'loops', 'rules', 'clients', 'toolsBy']) {
      has(`${kind}|error`, 'data-state="error"', 'Could not load: HTTP 500', 'role="alert"'); not(`${kind}|error`, 'gv-plot', 'gv-bars', 'No data in this window')
      has(`${kind}|unavailable`, 'data-state="unavailable"', 'Unavailable: this read took longer than the dashboard allows'); not(`${kind}|unavailable`, 'gv-plot', 'gv-bars')
      has(`${kind}|empty`, 'data-state="empty"', 'No data in this window', 'This is a real zero', 'data-testid="gv-empty"'); not(`${kind}|empty`, 'gv-plot', 'gv-bars', 'gv-table-toggle')
      has(`${kind}|loading`, 'data-state="loading"', 'Loading'); not(`${kind}|loading`, 'No data in this window', 'Could not load')
      has(`${kind}|ready`, 'data-state="ready"', 'data-testid="gv-table-toggle"', 'aria-pressed="false"', 'Show as table', 'role="group"', 'aria-label="')
    }
    has('firings|empty', 'No guard action fired in the last 7 days')
    has('clients|empty', 'for the selected clients')
    has('hidden', 'data-testid="gv-hidden-note"', 'hidden while a scope is picked')
    has('firings|ready', 'The first bucket starts at the window start, so it and its comparison value are partial.')
    // a ready stacked chart: the question as the title, a text alternative with the numbers, a legend, the footer with the unit and the comparison
    has('firings|ready', 'How often did the guard act, and how hard?', 'data-testid="gv-legend"', 'Same time, window before', 'actions per 6 hours, UTC', '7 in the last 7 days')
    assert.match(h['firings|ready'], /aria-label="How often did the guard act, and how hard\? 7 actions in the last 7 days, up 600% on the 7 days before \(1\)/)
    // bars: the figures are visible beside the bar, the bar is focusable and named, tool names are escaped, a rule links to the Rules tab
    has('rules|ready', 'data-testid="gv-bars"', 'Loop block', 'href="/guard?tab=rules"', 'tabindex="0"', '57.1%')
    has('toolsBy|ready', 'Bash&lt;script&gt;'); not('toolsBy|ready', 'Bash<script>')
    has('clients|ready', 'codex')
    // the health strip: tiles of the Overview structure; unreadable or empty figures are a dash with the reason, the unmeasurable one says so
    has('health|ready', 'data-testid="gv-health-block-rate"', 'data-slot="value"', '71.4%', 'Wrong blocks and time to resume', 'false-positive rate')
    has('health|error', '—', 'Could not be read'); not('health|error', '0.0%')
    has('health|empty', 'No guard action in the last 7 days')
    // the three mount sections: a collapsible with aria-expanded and aria-controls, one range switch and one client filter row
    for (const k of ['guard', 'secrets', 'tools']) {
      has(k, 'aria-expanded="true"', 'aria-controls="', 'data-testid="gv-controls"', 'aria-label="Time range"', 'aria-label="Filter the graphs by client"')
    }
    has('guard', 'data-testid="guard-graphs"', 'data-testid="gv-health"', 'data-testid="gv-firings"', 'data-testid="gv-rules"', 'data-testid="gv-clients"', 'data-testid="gv-loops"')
    not('guard', 'gv-scope-note'); has('guardScoped', 'gv-scope-note', 'not the runs picked above')
    has('secrets', 'data-testid="guard-graph-secrets"', 'data-testid="gv-secrets"')
    has('tools', 'data-testid="guard-graph-tools"', 'data-testid="gv-tools"', 'data-testid="gv-toolsBy"')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
