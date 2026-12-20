// Render test of the run's Trace tab and the alert links: spans show size, latency and cost; a selected score highlights the spans
// it used and names its evidence and reason; with the role, storage or a sealed scope closed no text appears; fixed-set filters
// are selects.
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

test('the trace tab renders spans, score evidence, and withholds text when a gate is closed', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-trace-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import RunSpansTab from ${P('components', 'run', 'RunSpansTab.jsx')}
import LowScoringRuns from ${P('components', 'ds', 'LowScoringRuns.jsx')}
import { traceBody, withheld } from ${P('ds', 'traceView.fixtures.js')}
const r = (el) => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const tab = (body, score) => r(<RunSpansTab runId="11111111-1111-4111-8111-111111111111" score={score} initial={body} />)
console.log('@@' + JSON.stringify({
  plain: tab(traceBody()),
  score: tab(traceBody(), 'faithfulness'),
  role: tab(traceBody(withheld.role), 'faithfulness'),
  storage: tab(traceBody(withheld.storage), 'faithfulness'),
  sealed: tab(traceBody(withheld.sealed), 'faithfulness'),
  noScore: tab(traceBody(), 'plan_adherence'),
  empty: tab({ ...traceBody(), spans: [], scores: [] }),
  alert: r(<LowScoringRuns metric="task_completion" agent="support" initial={{ runs: [{ run_id: '22222222-2222-4222-8222-222222222222', score: 0.2 }] }} />),
  alertClosed: r(<LowScoringRuns metric="task_completion" agent="support" />),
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
    for (const k of Object.keys(h)) h[k] = h[k].replace(/<!-- -->/g, '')
    // spans with size, latency and cost; kinds and scores are selects
    assert.ok(h.plain.includes('kb_search') && h.plain.includes('900 ms') && h.plain.includes('1.2 s') && h.plain.includes('$0.020') && h.plain.includes('400'))
    assert.ok(/<select[^>]*aria-label="Span kind"/.test(h.plain) && /<select[^>]*aria-label="Evaluation score"/.test(h.plain))
    assert.ok(h.plain.includes('Retrievals') && h.plain.includes('Plan steps'))
    assert.equal(h.plain.split('data-evidence="yes"').length - 1, 0)
    // a selected score highlights the spans it used and names evidence and reason
    assert.equal(h.score.split('data-evidence="yes"').length - 1, 2)
    assert.ok(h.score.includes('the answer claims a refund policy the context never states'))
    assert.ok(h.score.includes('Used retrieved context: kb_search') && h.score.includes('Used the answer: claude-sonnet') && h.score.includes('judge-m'))
    assert.ok(h.score.includes('refund question') === false) // turn titles are not rendered
    // a score without a matching plan says so
    assert.ok(h.noScore.includes('not measured: not_measurable_no_plan') && h.noScore.includes('Used the plan: no matching span recorded in this trace'))
    // closed gates: no text, the existing sentence, structure and numbers stay
    for (const [k, msg] of [['role', 'Your role cannot see stored text.'], ['storage', 'content storage is off by default'], ['sealed', 'Sealed scope: structure and metrics only']]) {
      assert.ok(h[k].includes(msg), k)
      assert.ok(!h[k].includes('refund policy') && !h[k].includes('Show command'), k)
      assert.ok(h[k].includes('kb_search') && h[k].includes('900 ms') && h[k].includes('Faithfulness: 2'), k)
    }
    assert.ok(h.score.includes('Show command') && !h.plain.includes('trace-withheld'))
    assert.ok(h.empty.includes('No spans were recorded') && h.empty.includes('No evaluation score is recorded'))
    // the alert link reads nothing until asked
    assert.ok(h.alertClosed.includes('Lowest-scoring runs') && !h.alertClosed.includes('href'))
    assert.ok(h.alert.includes('href="/runs/22222222-2222-4222-8222-222222222222?tab=trace&amp;view=spans&amp;score=task_completion"') && h.alert.includes('22222222 · 0.2'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
