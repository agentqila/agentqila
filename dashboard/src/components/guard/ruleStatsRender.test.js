// Render test of the Guard rules statistics: the rectangular chart in a row, the expanded panel, the page summary; and the off state
// (no chart anywhere, the table keeps its numbers).
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('row chart, expanded panel and summary render with their text alternatives and test ids', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-rs-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MiniChart, StatsPanel, StatsSummary } from ${P('components', 'guard', 'RuleStats.jsx')}
const pad = (a) => [...Array(30 - a.length).fill(0), ...a]
const busy = { fired: pad([0, 0, 0, 2, 3, 0, 4, 5]), blocked: pad([0, 0, 0, 1, 0, 0, 2, 5]), would_fire: pad([0, 0, 0, 0, 1, 0, 0, 0]) }
const quiet = { fired: pad([]), blocked: pad([]), would_fire: pad([]) }
const starts = Array.from({ length: 30 }, (_, i) => 1699920000 + i * 86400)
const stats = { status: 'ready', rules: { busy, quiet }, starts, unit: 'day' }
const out = {
  mini: renderToString(<MiniChart ruleId="busy" name="Busy rule" rule={busy} starts={starts} onOpen={() => {}} />),
  quiet: renderToString(<MiniChart ruleId="quiet" name="Quiet rule" rule={quiet} starts={starts} onOpen={() => {}} />),
  panel: renderToString(<StatsPanel ruleId="busy" name="Busy rule" rule={busy} starts={starts} />),
  summary: renderToString(<StatsSummary stats={stats} names={{ busy: 'Busy rule', quiet: 'Quiet rule' }} />),
}
console.log('@@' + JSON.stringify(out))
`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error', loader: { '.js': 'jsx', '.css': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')], plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }] })
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }), innerWidth: 1400, localStorage }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    // the row chart: a bordered rectangle, a button, a text alternative with the numbers, the total beside it
    assert.ok(h.mini.includes('data-testid="rule-chart-busy"') && h.mini.includes('class="rs-mini"') && h.mini.includes('width="160"') && h.mini.includes('height="48"'))
    assert.match(h.mini, /aria-label="Busy rule: 14 fired \(8 blocked\) and 1 would fire in the last 7 days; busiest day 5\./)
    assert.ok(h.mini.includes('data-testid="rule-chart-total-busy"') && />14</.test(h.mini))
    assert.ok(h.mini.includes('<title>') && h.mini.includes('would fire'), 'a tooltip per bar')
    // a quiet rule draws a flat baseline, not an empty gap
    assert.ok(h.quiet.includes('class="rs-base"') && !h.quiet.includes('class="rs-fired"') && /no firings in the last 7 days/.test(h.quiet))
    // the panel: 3:1 rectangle, range switch, numbers, legend, a note
    assert.ok(h.panel.includes('data-testid="rule-stats-busy"') && h.panel.includes('viewBox="0 0 540 180"') && h.panel.includes('role="img"'))
    for (const r of ['24h', '7d', '30d']) assert.ok(h.panel.includes(`data-testid="rule-range-${r}"`), r)
    assert.ok(h.panel.includes('aria-pressed="true"') && h.panel.includes('Would fire (shadow)') && h.panel.includes('Blocked'))
    assert.ok(h.panel.includes('data-testid="rule-stat-fired-busy"'))
    // the summary
    for (const id of ['rules-summary', 'sum-fired', 'sum-rate', 'sum-never', 'sum-noisy']) assert.ok(h.summary.includes(`data-testid="${id}"`), id)
    assert.ok(h.summary.includes('Busiest rules') && h.summary.includes('Busy rule'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

test('statistics off: the rules table keeps its numbers and renders no chart or summary; the switch is only for who may change it', () => {
  const src = readFileSync(join(DASH, 'src', 'components', 'guard', 'RulesTab.jsx'), 'utf8')
  assert.match(src, /const charts = stats\.status === 'ready'/)
  assert.match(src, /\{charts \? <StatsSummary/)
  assert.match(src, /\{charts && stats\.rules\[r\.id\] \? <MiniChart/)
  assert.ok(src.includes('<div className="rule-sub">{s.counts}</div>'), 'the numbers stay in the row')
  for (const id of ['rule-row-${r.id}', 'new-rule', 'rules-message']) assert.ok(src.includes(id), id)
  const rs = readFileSync(join(DASH, 'src', 'components', 'guard', 'RuleStats.jsx'), 'utf8')
  assert.match(rs, /if \(r\.status === 403\) \{ if \(!dead\) setState\(\{ status: 'off'/)
  assert.match(rs, /if \(!row\) return null/)   // not allowed to read the Features control: no switch
  assert.match(rs, /desired: on \? 'off' : 'on'/)
})
