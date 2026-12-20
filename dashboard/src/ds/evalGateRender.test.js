// Render test of the compare page's gate result: banner, per-metric table with shape+text badges, regressed items, actions.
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

test('gate result: banner, table, regressed items, actions', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-gate-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import GateResult, { GateActions } from ${P('components', 'EvalGate.jsx')}
import { itemHref } from ${P('ds', 'evalGate.js')}
const m = (o) => ({ base_mean: 1, cand_mean: 0.8, delta: -0.2, ci_low: -0.3, ci_high: -0.1, paired_n: 20, regressed_items: [], regressed_items_total: 0, ...o })
const make = (verdict, exit, metrics, reasons = []) => ({ verdict, exit_code: exit, baseline: { run_id: 'b' }, candidate: { run_id: 'run-cand', dataset_name: 'golden', judge_model: '' },
  metrics, reasons, method: { test: 'exact sign test', interval: 'bootstrap', correction: 'Holm', seed: 7 }, policy: { min_items: 10, effect_size: 0.05, alpha: 0.05, required_metrics: ['*'] } })
const pass = make('pass', 0, [m({ metric: 'tool_call', verdict: 'unchanged', reason: 'within_noise', delta: 0, ci_low: -0.01, ci_high: 0.01 }), m({ metric: 'plan', verdict: 'improved', reason: 'significant_gain', delta: 0.2, ci_low: 0.1, ci_high: 0.3 })])
const bad = make('regressed', 1, [m({ metric: 'trajectory_match', verdict: 'regressed', reason: 'significant_drop', regressed_items: [{ item_id: 's09', delta: -1, reason: 'pass_to_fail' }, { item_id: 's05', delta: -0.4, reason: 'score_drop' }], regressed_items_total: 12 })],
  [{ metric: 'trajectory_match', code: 'regressed', message: 'trajectory_match: mean -0.2', blocking: true }])
const nc = make('not_comparable', 2, [m({ metric: 'answer', verdict: 'not_comparable', reason: 'judge_changed', delta: null, ci_low: null, ci_high: null, paired_n: 0 })],
  [{ metric: 'answer', code: 'judge_changed', message: 'answer: judge or rubric differs', blocking: true }])
const R = (res) => renderToString(<MemoryRouter><GateResult res={res} runHref={itemHref} currentItem="s05" /></MemoryRouter>)
console.log('@@' + JSON.stringify({ pass: R(pass), bad: R(bad), nc: R(nc),
  actions: renderToString(<GateActions pinReason="" onPin={() => {}} onDownload={() => {}} busy={false} message="" />),
  blocked: renderToString(<GateActions pinReason="only a complete run can be a baseline" onPin={() => {}} onDownload={() => {}} busy={false} message="Pinning needs workspace admin." />) }))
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
    // banner: outcome word + shape + exit code, for pass, regression and not comparable
    assert.ok(h.pass.includes('data-verdict="pass"') && h.pass.includes('Gate passed') && h.pass.includes('exit code <!-- -->0'))
    assert.ok(h.bad.includes('data-verdict="regressed"') && h.bad.includes('Gate failed: regressed') && h.bad.includes('exit code <!-- -->1'))
    assert.ok(h.nc.includes('Gate failed: not comparable') && h.nc.includes('judge model or rubric version differs'))
    // table: a badge per metric with shape and word; delta and interval
    assert.ok(h.pass.includes('data-testid="verdict-improved"') && h.pass.includes('Improved') && h.pass.includes('data-testid="verdict-unchanged"') && h.pass.includes('Unchanged'))
    assert.ok(h.bad.includes('▼') && h.bad.includes('Regressed') && h.bad.includes('-0.200') && h.bad.includes('-0.300 to -0.100'))
    assert.ok(h.nc.includes('Not comparable') && h.nc.includes('—'))
    // regressed items: ids as links back to this page with the run and item, the current one marked, the remainder counted
    assert.ok(h.bad.includes('candidate=run-cand&amp;item=s09#eval-compare') && h.bad.includes('was passing, now failing'))
    assert.ok(h.bad.includes('aria-current="true"') && h.bad.includes('and <!-- -->10<!-- --> more'))
    assert.ok(h.pass.includes('No item got worse'))
    // method and policy are stated
    assert.ok(h.bad.includes('exact sign test') && h.bad.includes('at least 10 paired items'))
    // actions: pin enabled; or disabled with the reason printed as text; two downloads
    assert.ok(h.actions.includes('data-testid="gate-pin"') && !h.actions.includes('aria-disabled') && h.actions.includes('Download markdown') && h.actions.includes('Download JUnit XML'))
    assert.ok(h.blocked.includes('aria-disabled="true"') && h.blocked.includes('Not available: ') && h.blocked.includes('only a complete run') && h.blocked.includes('Pinning needs workspace admin.'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
