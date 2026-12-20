// Render test (react-dom/server over an esbuild bundle, like hubMount.test.js): every figure tile has the same child structure,
// the spend tile's breakdown rows and No data row follow one grid, the trend arrow shows direction while the colour shows the
// sentiment, the origin coverage tile keeps its structure in every state, and the Running now section folds with the same
// semantics as Needs attention and shows a failed read as 'not available (reason)'.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync, readFileSync } from 'node:fs'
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
import StatTile from ${p('components', 'ds', 'StatTile.jsx')}
import NoData from ${p('components', 'ds', 'NoData.jsx')}
import { CoverageTile } from ${p('components', 'ds', 'PathSplit.jsx')}
import { TrendTile } from ${p('components', 'ds', 'Trend.jsx')}
import NeedsAttention from ${p('components', 'ds', 'NeedsAttention.jsx')}
import Collapsible from ${p('components', 'ds', 'Collapsible.jsx')}
import { RunningNowView } from ${p('components', 'ds', 'RunningNowSection.jsx')}
const R = (el) => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const spendBreakdown = [{ label: 'In runs', value: '$212.34', to: '/runs?sort=cost' }, { label: 'Unattributed', value: '$0.00' }, { label: 'Saved by caching', value: '$1971.53' },
  { label: 'Thinking (output, est.)', value: '$13.72 · 48%' }, { label: 'Acting (tool calls) (output, est.)', value: '$14.29 · 48%' }, { label: 'Answering (output, est.)', value: '$0.98 · 4%' },
  { label: 'Share of monthly budget', node: <NoData id="overview.budget-share" compact reason="no monthly budget set" />, note: 'no monthly budget set' }]
const tiles = {
  spend: R(<StatTile testid="t-spend" label="Spend · in window" value="$212.34" sub="2,637 LLM calls · priced with today's price table" breakdown={spendBreakdown} view={{ to: '/cost', label: 'View spend' }} trend={{ values: [1, 1, 2, 2], higherIsBetter: false }} guide={{ answers: 'x', watch: 'y', action: { label: 'Open', to: '/runs' } }} />),
  plain: R(<StatTile testid="t-plain" label="Runs" value={12} sub="3 subagent runs" />),
  bare: R(<StatTile testid="t-bare" label="Guard" value="—" />),
  needs: R(<StatTile testid="t-needs" label="Evaluation" value="needs data" sub="not scored" trend={{ values: [], higherIsBetter: true }} view={{ to: '/quality/results' }} />),
  badge: R(<StatTile testid="t-badge" label="Budget · this month" badge={<span>OK</span>} value="$1 / $2" sub="forecast $2">{<div>bar</div>}</StatTile>),
  trendNoData: R(<TrendTile testid="t-tnd" title="Anomalies per day" noData="overview.anomalies-trend" />),
  trendFig: R(<TrendTile testid="t-tf" title="Latency" value="2 s" values={[1, 1, 2, 2]} higherIsBetter={false} />),
  covNone: R(<CoverageTile coverage={null} />),
  covZero: R(<CoverageTile coverage={{ total: 42, legacy: 0, judged: 42, unknown: 0, unknown_rate: 0, unknown_reasons: {} }} />),
  covNa: R(<CoverageTile coverage={{ total: 5, legacy: 5, judged: 0, unknown: 0, unknown_rate: null, unknown_reasons: {} }} />),
  covSome: R(<CoverageTile coverage={{ total: 100, legacy: 90, judged: 10, unknown: 4, unknown_rate: 0.4, unknown_reasons: { hook: 3 } }} />),
}
const rn = (view, open) => R(<RunningNowView view={view} open={open} onToggle={() => {}} nowMs={Date.parse('2026-11-08T12:00:00Z')} to={(x) => '/w/ws1' + x} />)
const data = { window_s: 120, count: 34, truncated: true, runs: [{ run_id: 'aaaaaaaa-0000-0000-0000-000000000001', client: 'claude-code', client_label: 'Claude Code', model: 'claude-opus-5-5', started_at: '2026-11-08T11:55:00Z', last_activity_at: '2026-11-08T11:59:40Z', tool_in_flight: 'Bash', calls: 12, cost_usd: 1.5 },
  { run_id: 'bbbbbbbb-0000-0000-0000-000000000002', client: '', client_label: 'Unknown', model: null, started_at: null, last_activity_at: '2026-11-08T11:59:50Z', tool_in_flight: null, calls: 0, cost_usd: null }] }
const R0 = '7134db3d-0000-0000-0000-000000000001', K1 = '3f2a91bc-0000-0000-0000-000000000002', K2 = '9c1d00aa-0000-0000-0000-000000000003'
const nowS = Date.parse('2026-11-08T12:00:00Z') / 1000
const er = (o) => ({ run_id: R0, parent_run_id: '', client: 'claude_code', agent_type: '', name: '', activity: 'computing', state: 'estimate', p50_s: 700, p10_s: 400, p90_s: 1000, requests: 8, cost_usd: 0.5, last_activity: nowS - 3, started_at: nowS - 900, tool_in_flight: null, model: 'claude-opus-5-5', elapsed_active_s: 300, ...o })
const live = { counts: {}, runs: [
  er({ state: 'not_enough_history', n: 8, min_n: 30 }),
  er({ run_id: K1, parent_run_id: R0, agent_type: 'Explore', name: 'Graphs for Safety and Guard analytics', tool_in_flight: 'Bash', last_activity: nowS - 42 }),
  er({ run_id: K2, parent_run_id: R0, agent_type: 'general-purpose', name: 'Review guard-graphs branch', activity: 'maybe_waiting', state: 'maybe_waiting', idle_s: 200, last_activity: nowS - 200 }),
  er({ run_id: 'aaaaaaaa-0000-0000-0000-00000000000a', parent_run_id: 'bbbbbbbb-0000-0000-0000-00000000000b', parent_visible: false, agent_type: 'Explore', name: 'Orphan task', last_activity: nowS - 50 }),
  er({ run_id: 'cccccccc-0000-0000-0000-00000000000c', parent_run_id: 'dddddddd-0000-0000-0000-00000000000d', parent_visible: true, name: 'Child of an unlisted session', activity: 'waiting', state: 'waiting', idle_s: 900, last_activity: nowS - 900 }),
] }
const many = { counts: {}, runs: Array.from({ length: 7 }, (_, i) => er({ run_id: 'e000000' + i + '-0000-0000-0000-000000000000', last_activity: nowS - 10 * (i + 1), state: 'estimate' })) }
const rne = (data, open, extra = {}) => R(<RunningNowView view={{ phase: 'ok', data, error: '', source: 'eta' }} open={open} onToggle={() => {}} nowMs={Date.parse('2026-11-08T12:00:00Z')} to={(x) => '/w/ws1' + x} {...extra} />)
const etaSections = {
  grouped: rne(live, true),
  capped: rne(many, true),
  expanded: rne(many, true, { expanded: true }),
  empty: rne({ runs: [], counts: {} }, true),
  failed: R(<RunningNowView view={{ phase: 'ok', data: null, error: 'HTTP 500', source: 'eta' }} open onToggle={() => {}} nowMs={0} to={(x) => x} />),
  off: rne({ runs: [], counts: {}, unavailable: 'disabled' }, true),
  filtered: rne(live, true, { clients: ['codex'] }),
  searched: rne(live, true, { query: 'graphs' }),
  nomatch: rne(live, true, { query: 'zzz' }),
  wide: rne({ counts: {}, runs: [er({}), ...[1, 2, 3, 4].map(i => er({ run_id: 'f000000' + i + '-0000-0000-0000-000000000000', parent_run_id: R0, name: 'Task ' + i }))] }, true),
  wideOpen: rne({ counts: {}, runs: [er({}), ...[1, 2, 3, 4].map(i => er({ run_id: 'f000000' + i + '-0000-0000-0000-000000000000', parent_run_id: R0, name: 'Task ' + i }))] }, true, { folds: { [R0]: true } }),
  deep: rne({ counts: {}, runs: [er({}), er({ run_id: K1, parent_run_id: R0, root_run_id: R0, parent_visible: true }), er({ run_id: K2, parent_run_id: K1, root_run_id: R0, parent_visible: true }), er({ run_id: 'cccccccc-0000-0000-0000-00000000000c', parent_run_id: 'bbbbbbbb-0000-0000-0000-00000000000b', parent_visible: false, hidden_root: 'h1' })] }, true),
}
const sections = {
  open: rn({ phase: 'ok', data, error: '' }, true),
  folded: rn({ phase: 'ok', data, error: '' }, false),
  empty: rn({ phase: 'ok', data: { window_s: 120, count: 0, runs: [], truncated: false }, error: '' }, false),
  failed: rn({ phase: 'ok', data: null, error: 'HTTP 503' }, true),
  timedOut: rn({ phase: 'ok', data: { available: false, reason: 'this read took longer than the dashboard allows (10 s)', count: 0, runs: [] }, error: '' }, true),
  limited: rn({ phase: 'limited', data: null, error: '' }, false),
  wait: rn({ phase: 'wait', data: null, error: '' }, false),
  loading: rn({ phase: 'loading', data: null, error: '' }, true),
  needsAttention: R(<NeedsAttention items={[{ id: 'a', severity: 'high', title: 'x', action: { label: 'Open', to: '/runs' } }]} />),
  collapsible: R(<Collapsible title="By path" testid="path-split"><p>body</p></Collapsible>),
  foldClosed: R(<Collapsible title="Top fixes this week" testid="tf" defaultOpen={false} remember count="5 fixes"><p>body</p></Collapsible>),
  foldOpenNoBadge: R(<Collapsible title="Top fixes this week" testid="tf" count="5 fixes"><p>body</p></Collapsible>),
  foldFailed: R(<Collapsible title="LLM spend" testid="ls" defaultOpen={false} status={{ text: 'Could not load', tone: 'error' }}><p>body</p></Collapsible>),
}
console.log('@@' + JSON.stringify({ tiles, sections, etaSections }))
`

let out
test('render the tiles and the Running now section', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-ovw-'))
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
  assert.ok(out.tiles.spend && out.sections.open)
})

const slots = (html) => [...html.matchAll(/data-slot="([a-z]+)"/g)].map((m) => m[1])
const SLOTS = ['label', 'value', 'sub', 'trend', 'breakdown', 'extra', 'footer']

test('every tile has the same child structure: label, value, sub, trend, breakdown, extra, footer', () => {
  for (const k of ['spend', 'plain', 'bare', 'needs', 'badge', 'trendNoData', 'trendFig', 'covNone', 'covZero', 'covNa', 'covSome']) {
    assert.deepEqual(slots(out.tiles[k]), SLOTS, `${k} slots`)
    assert.match(out.tiles[k], /data-slot="label"[^>]*>/)
  }
})

test('every tile uses the same label style and tabular figures, wraps inside itself and cannot push its neighbours', () => {
  for (const k of Object.keys(out.tiles)) {
    const h = out.tiles[k]
    assert.match(h, /cc-text-meta uppercase tracking-wider text-gray-400 font-mono/, `${k} label style`)
    assert.match(h, /tabular-nums/, `${k} tabular figures`)
    assert.match(h, /class="glass-card p-4 flex flex-col min-w-0 h-full"/, `${k} tile shell`)
    assert.match(h, /data-slot="sub"[^>]*>|<div class="[^"]*break-words flex-1" data-slot="sub"/, `${k} sub wraps and takes the spare height`)
  }
})

test('the spend tile: breakdown rows in one two-column grid, figures right-aligned and tabular, No data row aligned with its reason', () => {
  const h = out.tiles.spend
  assert.match(h, /<dl class="mt-2 grid grid-cols-\[minmax\(0,1fr\)_auto\][^"]*" data-testid="tile-breakdown">/)
  for (const t of ['In runs', 'Unattributed', 'Saved by caching', 'Thinking (output, est.)', '$13.72 · 48%', 'Acting (tool calls) (output, est.)', '$14.29 · 48%', 'Answering (output, est.)', '$0.98 · 4%', '$212.34', '$1971.53']) {
    assert.ok(h.includes(t.replace('&', '&amp;')) || h.includes(t.replace(/'/g, '&#x27;')), `shows ${t}`)
  }
  assert.equal((h.match(/<dt /g) || []).length, 7)
  assert.equal((h.match(/<dd class="text-gray-300 text-right tabular-nums whitespace-nowrap"/g) || []).length, 7)   // one figure cell per row, all right-aligned
  assert.match(h, /data-testid="no-data"/)
  assert.match(h, /Share of monthly budget/)
  assert.match(h, /no monthly budget set/)
  assert.equal((h.match(/data-testid="no-data"/g) || []).length, 1)                                    // No data only where data is missing
  assert.ok(h.includes("priced with today&#x27;s price table"))
})

test('the trend row is its own row of one height; the arrow is the direction, the colour and the word the sentiment', () => {
  const h = out.tiles.spend
  assert.match(h, /data-testid="spark" data-direction="worsening" data-moved="up"/)
  assert.match(h, /min-h-\[2rem\]/)
  assert.ok(h.includes('<span>▲</span> Rising · up 100% vs first half'))
  assert.match(h, /text-amber-300/)
  assert.ok(!h.includes('▼'), 'spend rising never shows a down arrow')
  assert.match(h, /<span class="font-bold">worse<\/span>/)
  assert.match(h, /class="sr-only">Trend: rising, up 100 percent compared with the first half of the window, which is worse\./)
  assert.ok(!/Worsening/.test(h))
  const needs = out.tiles.needs
  assert.match(needs, /data-direction="needs data"[^>]*>Trend: needs data/)
  assert.match(needs, /min-h-\[2rem\]/)
  const fig = out.tiles.trendFig
  assert.match(fig, /data-moved="up"/)
})

test('a capture gap tile keeps the structure and says No data where the figure would be', () => {
  const h = out.tiles.trendNoData
  assert.match(h, /data-slot="value"[^>]*><span[^>]*data-testid="no-data"[^>]*>(?:No data|Not recorded yet)<\/span>/)
  assert.ok(!h.includes('data-testid="spark"'))
})

test('origin coverage: a zero unknown rate is a figure, n/a says why, no answer is No data with the reason, always the same structure', () => {
  assert.ok(out.tiles.covZero.includes('100% decided') && out.tiles.covZero.includes('0 of 42 classifiable runs unknown'))
  assert.ok(!out.tiles.covZero.includes('data-testid="no-data"'))
  assert.ok(out.tiles.covNa.includes('n/a') && out.tiles.covNa.includes('no classifiable run in this window') && !out.tiles.covNa.includes('data-testid="no-data"'))
  assert.match(out.tiles.covNone, /data-testid="no-data"[^>]*>No data/)
  assert.ok(out.tiles.covNone.includes('not available: the coverage read failed'))
  assert.ok(out.tiles.covSome.includes('60% decided') && out.tiles.covSome.includes('4 of 10 classifiable runs unknown') && out.tiles.covSome.includes('3 a hook prompt'))
  assert.ok(out.tiles.covSome.includes('text-amber-300'))
})

test('Running now: header, count badge, honest subtitle, fold semantics like Needs attention', () => {
  const h = out.sections.open
  assert.match(h, /data-testid="running-now-section"[^>]*aria-label="Running now"/)
  assert.match(h, /<h3[^>]*>Running now <span[^>]*data-testid="running-now-section-badge">34<\/span><\/h3>/)
  assert.match(h, /activity in the last 2 min; the proxy cannot see a run(&#x27;|')s true state/)
  assert.match(h, /<button type="button" aria-expanded="true" aria-controls="running-now-section-panel"/)
  assert.match(h, /id="running-now-section-panel"/)
  assert.ok(!/id="running-now-section-panel" hidden/.test(h) && !/hidden="" id="running-now-section-panel"/.test(h))
  assert.match(h, /34 running, newest 2 shown/)
  assert.equal((h.match(/data-testid="running-now-row"/g) || []).length, 2)
  assert.ok(h.includes('href="/w/ws1/runs/aaaaaaaa-0000-0000-0000-000000000001"'))
  assert.ok(h.includes('claude-opus-5-5') && h.includes('Bash') && h.includes('in flight') && h.includes('12 calls') && h.includes('$1.50 est.'))
  assert.ok(h.includes('—'), 'unknown values show the dash')
  assert.ok(!/undefined|NaN|\bnull\b/.test(h))
  const folded = out.sections.folded
  assert.match(folded, /aria-expanded="false" aria-controls="running-now-section-panel"/)
  assert.match(folded, /id="running-now-section-panel"[^>]*hidden|hidden=""[^>]*id="running-now-section-panel"/)
  assert.ok(folded.includes('34 running, newest 2 shown'), 'the folded header still says what is running')
})

test('Running now: nothing running, not available, limited and waiting states are said, not silent', () => {
  assert.ok(out.sections.empty.includes('Nothing running') && out.sections.empty.includes('aria-expanded="false"'))
  assert.match(out.sections.empty, /data-testid="running-now-section-badge">0</)
  assert.ok(out.sections.failed.includes('not available (HTTP 503)'))
  assert.ok(out.sections.failed.includes('data-testid="running-now-section-badge">—<'))
  assert.ok(out.sections.timedOut.includes('not available (this read took longer than the dashboard allows (10 s))'))
  assert.ok(out.sections.limited.includes('organization-wide figures need an org-wide read'))
  assert.ok(out.sections.wait.includes('Checking what is running'))
  assert.ok(out.sections.loading.includes('Reading…'))
  for (const k of ['failed', 'timedOut', 'limited', 'wait', 'loading']) assert.ok(!out.sections[k].includes('data-testid="running-now-row"'), `${k} lists no rows`)
})

test('the three foldable Overview sections share one fold pattern: chevron button with aria-expanded and aria-controls naming the panel, heading inside the button', () => {
  for (const [k, id] of [['open', 'running-now-section-panel'], ['needsAttention', 'needs-attention-panel'], ['collapsible', null]]) {
    const h = out.sections[k]
    const m = h.match(/<button type="button" aria-expanded="true" aria-controls="([^"]+)"/)
    assert.ok(m, `${k}: button with aria-expanded and aria-controls`)
    if (id) assert.equal(m[1], id)
    assert.ok(h.includes(`id="${m[1]}"`), `${k}: the controlled panel exists`)
    assert.match(h, /<button[^>]*>.*?▶.*?<h3 class="text-sm font-bold text-white">.*?<\/h3><\/button>/s, `${k}: chevron and heading in the button`)
  }
})

test('a landing panel folded by default shows its count in the header, keeps the body mounted, and a failed read shows in the header', () => {
  const c = out.sections.foldClosed
  assert.match(c, /aria-expanded="false"/)
  assert.match(c, /data-testid="fold-count"[^>]*>5 fixes</)
  assert.match(c, /hidden=""[^>]*><p>body<\/p>/, 'body stays mounted but hidden')
  assert.ok(!out.sections.foldOpenNoBadge.includes('fold-count'), 'the badge shows only while closed')
  assert.match(out.sections.foldFailed, /role="alert"[^>]*data-testid="fold-status"[^>]*>Could not load</)
})

test('the Overview panels are folded by default and the Runs page has one search box', async () => {
  const { readFileSync } = await import('node:fs')
  const ov = readFileSync(join(DASH, 'src', 'pages/Overview.jsx'), 'utf8')
  for (const t of ['LLM spend', 'Most expensive runs', 'Trends', 'Pipeline across runs']) assert.match(ov, new RegExp('<Collapsible nested title="' + t + '[^>]*defaultOpen=\{false\}'), t)
  const runs = readFileSync(join(DASH, 'src', 'pages/Runs.jsx'), 'utf8')
  assert.ok(!runs.includes('useTableFilter') && !runs.includes('f.bar'), 'no second client-side filter on Runs')
  assert.match(runs, /<InfoTip label="About run search"[^>]*>Server search runs before pagination/)
})

test('no Overview source shows double-encoded text (a dash or ellipsis that reads as a-circumflex euro)', async () => {
  const { readFileSync } = await import('node:fs')
  for (const f of ['pages/Overview.jsx', 'components/ds/PathSplit.jsx', 'components/LlmSpendPanel.jsx', 'components/ds/StatTile.jsx', 'components/ds/RunningNowSection.jsx']) {
    const s = readFileSync(join(DASH, 'src', f), 'utf8')
    assert.ok(!/[\u00c2\u00c3\u00e2][\u0080-\u00bf\u0152\u0153\u0160\u0161\u0178\u017d\u017e\u0192\u02c6\u02dc\u2013\u2014\u2018-\u201e\u2020-\u2022\u2026\u2030\u2039\u203a\u20ac\u2122]/.test(s), `${f} has mojibake`)
  }
})

const rowsIn = (h) => (h.match(/data-testid="running-now-row"/g) || []).length

test('Running now (one list): sessions and sub-agents grouped, each a tagged link, with state, chip, tool and last activity', () => {
  const h = out.etaSections.grouped
  assert.equal(rowsIn(h), 5, 'every active run appears exactly once')
  assert.equal((h.match(/data-testid="eta-chip"/g) || []).length, 4, 'each run carries its estimate chip; an idle run says idle since instead (running-now-v3)')
  assert.match(h, /data-testid="running-now-idle">idle since \d\d:\d\d</)
  assert.ok(!h.includes('Time left'), 'the separate Time left list is retired')
  assert.ok(h.includes('claude_code · run <!-- -->7134db3d') || h.includes('claude_code · run 7134db3d'), 'session label')
  assert.ok(h.includes('sub-agent · Explore · Graphs for Safety and Guard analytics'))
  assert.ok(h.includes('sub-agent · general-purpose · Review guard-graphs branch'))
  assert.match(h, /aria-label="Open sub-agent run 3f2a91bc: Graphs for Safety and Guard analytics"/)
  assert.match(h, /aria-label="Open session run 7134db3d"/)
  assert.ok(h.includes('href="/w/ws1/runs/3f2a91bc-0000-0000-0000-000000000002"'))
  assert.ok(h.includes('href="/w/ws1/runs/7134db3d-0000-0000-0000-000000000001?tab=agents"'), 'the agents view of the root')
  assert.ok(h.includes('2 sub-agents'))
  assert.ok(h.includes('Bash') && h.includes('in flight') && h.includes('42 s ago') && h.includes('8 calls') && h.includes('$0.50 est.'))
  assert.ok(h.includes('maybe waiting') && h.includes('data-state="maybe_waiting"') && h.includes('data-state="not_enough_history"') && h.includes('data-state="estimate"') && !h.includes('Waiting since'))
  assert.ok(h.includes('data-testid="eta-tip"'), 'the info tip stays')
  assert.ok(!/undefined|NaN|\bnull\b/.test(h))
})

test('Running now (one list): the summary sentence is the subtitle, the history shortfall is a group note and not a row', () => {
  const h = out.etaSections.grouped
  assert.match(h, /data-testid="running-now-section-subtitle">5 runs active: 3 computing, 1 maybe waiting, 1 idle</)
  assert.match(h, /data-testid="running-now-section-badge">5</)
  assert.match(h, /data-testid="running-now-notes"[^>]*><li[^>]*>claude_code estimates: not enough history yet \(8 of 30 finished runs\)<\/li>/)
})

test('Running now (one list): a session not listed is a linked reference, a parent outside the workspace is redacted and not linked', () => {
  const h = out.etaSections.grouped
  assert.ok(h.includes('href="/w/ws1/runs/dddddddd-0000-0000-0000-00000000000d"'), 'visible but unlisted parent is linked')
  assert.ok(h.includes('sub-agent of a run outside this workspace') && h.includes('data-testid="running-now-redacted"'))
  assert.ok(!h.includes('bbbbbbbb'), 'the hidden parent id never reaches the page')
  assert.ok(h.includes('the run itself has no activity listed'))
})

test('Running now (one list): capped to 5 top runs with show all (aria-expanded, aria-controls) and the Runs, active only link', () => {
  const c = out.etaSections.capped
  assert.equal(rowsIn(c), 5)
  assert.ok(c.includes('7 top runs, 7 runs active'))
  assert.match(c, /<button type="button" aria-expanded="false" aria-controls="running-now-list"[^>]*data-testid="running-now-show-all">show all 7</)
  assert.ok(c.includes('id="running-now-list"') && c.includes('href="/w/ws1/runs?active=1"') && c.includes('Runs, active only'))
  const e = out.etaSections.expanded
  assert.equal(rowsIn(e), 7)
  assert.match(e, /aria-expanded="true" aria-controls="running-now-list"[^>]*data-testid="running-now-show-all">show fewer</)
  assert.ok(!out.etaSections.grouped.includes('running-now-show-all'), 'no cap row when within the cap')
})

test('Running now (one list): empty, failed, estimates switched off and a client filter are said, not silent', () => {
  assert.ok(out.etaSections.empty.includes('No run has been active in the last hour.') && out.etaSections.empty.includes('data-testid="running-now-section-badge">0<'))
  assert.equal(rowsIn(out.etaSections.empty), 0)
  assert.ok(out.etaSections.failed.includes('not available (HTTP 500)') && out.etaSections.failed.includes('data-testid="running-now-section-badge">—<'))
  assert.ok(out.etaSections.off.includes('not available (The run estimate is switched off on this install (CC_ETA).)'))
  assert.equal(rowsIn(out.etaSections.filtered), 0)
  assert.ok(out.etaSections.filtered.includes('No run has been active in the last hour.'))
})

test('Running now without estimates (the capability is excluded): the same rows with no chips', () => {
  const h = out.sections.open
  assert.equal(rowsIn(h), 2)
  assert.ok(!h.includes('data-testid="eta-chip"'))
  assert.ok(h.includes('claude-code · run <!-- -->aaaaaaaa') || h.includes('claude-code · run aaaaaaaa'))
})

test('Running now: a grandchild is indented one level deeper than its parent; a redacted row carries no id and is a sub-agent', () => {
  const h = out.etaSections.deep
  assert.ok(h.includes('data-depth="1"') && h.includes('data-depth="2"'))
  assert.ok(!h.includes('bbbbbbbb') && h.includes('sub-agent of a run outside this workspace'))
  assert.equal((h.match(/data-kind="session"/g) || []).length, 1)
})

test('Running now v2: every parent folds with a real button (aria-expanded, aria-controls to its child list); more than 3 children start collapsed', () => {
  const h = out.etaSections.grouped
  const m = h.match(/<button type="button" aria-expanded="true" aria-controls="(rn-[^"]+)"[^>]*data-testid="running-now-fold"/)
  assert.ok(m, 'fold button'); assert.ok(h.includes(`id="${m[1]}"`))
  assert.ok(h.includes('data-testid="running-now-expand-all"') && h.includes('data-testid="running-now-collapse-all"'))
  const w = out.etaSections.wide
  assert.match(w, /aria-expanded="false"[^>]*data-testid="running-now-fold"/)
  assert.equal(rowsIn(w), 1, 'children of a collapsed parent are not listed')
  assert.ok(w.includes('4 sub-agents'))
  assert.equal(rowsIn(out.etaSections.wideOpen), 5, 'a saved choice opens it')
})

test('Running now v2: the parent summary says count, running time and soonest estimate, the dash when unknown', () => {
  const h = out.etaSections.grouped
  assert.ok(h.includes('data-testid="running-now-parent-summary"'))
  assert.ok(h.includes('15 min since start'))
  assert.ok(h.includes('soonest ~12 min left est.'))
  assert.ok(!/undefined|NaN|null/.test(out.etaSections.wide))
})

test('Running now v2: search is a labelled search landmark; matches are marked, ancestors stay, the count is announced politely', () => {
  const h = out.etaSections.searched
  assert.match(h, /role="search"/)
  assert.match(h, /<input[^>]*type="search"[^>]*aria-label="Search running runs"/)
  assert.ok(h.includes('<mark'))
  assert.match(h, /aria-live="polite"[^>]*>Showing 2 of 5 runs</)
  assert.ok(h.includes('<mark'), 'the match is marked')
  assert.equal(rowsIn(h), 3, 'the two matching sub-agents (Graphs..., guard-graphs) and their session')
  const n = out.etaSections.nomatch
  assert.ok(n.includes('No running run matches &quot;zzz&quot;') || n.includes('No running run matches "zzz"'))
  assert.ok(n.includes('data-testid="running-now-search-clear"'))
  assert.equal(rowsIn(n), 0)
})

test('Running now v2: short ids are monospace with a copy button; a hidden parent has neither', () => {
  const h = out.etaSections.grouped
  assert.match(h, /aria-label="Copy run id 3f2a91bc"/)
  assert.ok(!h.includes('Copy run id bbbbbbbb'))
  assert.ok(!/text-\[(8|9|10|11)px\]/.test(readFileSync(join(DASH, 'src', 'components', 'ds', 'RunningNowSection.jsx'), 'utf8')), 'no tiny text in the redesigned panel')
})
