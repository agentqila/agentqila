// Render test of the Quality > Evaluation front door (react-dom/server over an esbuild bundle, like hubMount.test.js): the empty
// install ("Start here" with three steps), a populated install (action, cards, links), a failed read, a timeout, the feature off,
// and loading; under a workspace prefix the links keep it. Static markup: effects do not run, so each state is given as a `read`.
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
const fwd = (p) => p.split(String.fromCharCode(92)).join('/')

const group = (o = {}) => ({ metric: 'faithfulness', rubric_version: 2, judge_model: 'claude-x', n: 12, status: 'too_few_labels', kappa: null, ...o })
const full = {
  datasets: { count: 3, items: 120, latest: [{ name: 'faq', version: 'v3', items: 50 }] }, runs: { count: 5 },
  last_run: { run_id: 'abcdef1234567890', dataset_name: 'faq', dataset_version: 'v3', target_label: '', judge_model: 'claude-x', status: 'complete', spend_usd: 0.1,
    created_at: new Date(Date.now() - 2 * 3600e3).toISOString(), rubrics: [], judged_cells: 50, pass_rate: 0.92, gate_pass: true, gate_default: true },
  compare: { verdict: 'better', base_run_id: 'r0', cand_run_id: 'abcdef1234567890', metrics: 1 },
  calibration: { min_labels: 30, kappa_bar: 0.6, groups: [group()] },
  production: { state: 'not_running', runs_today: 0, judged_traces_today: 0, spend_usd_today: 0, cap_usd: 1 }, drift: { alerts_7d: 2 },
}
const empty = { ...full, datasets: { count: 0, items: 0, latest: [] }, runs: { count: 0 }, last_run: null, compare: null, calibration: { min_labels: 30, kappa_bar: 0.6, groups: [] }, drift: { alerts_7d: 0 } }
const ok = (data) => ({ data, status: 200, error: '', loading: false })
const SCENES = {
  loading: { read: { data: null, status: 0, error: '', loading: true } },
  off: { read: { data: { error: 'evaluation needs the database' }, status: 503, error: 'evaluation needs the database', loading: false } },
  failed: { read: { data: { error: 'evaluation read failed' }, status: 503, error: 'evaluation read failed', loading: false } },
  timeout: { read: ok({ available: false, timed_out: true, reason: 'x' }) },
  empty: { read: ok(empty) },
  full: { read: ok(full) },
  ws: { read: ok(full), at: '/w/ws1/offline-eval', base: '/w/ws1/offline-eval' },
  unknown: { read: ok({ ...full, drift: { alerts_7d: null } }) },
  norun: { read: ok({ ...full, last_run: null, compare: null, drift: { alerts_7d: 0 } }) },
}

test('the front door renders every state, with honest text and working links', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-efd-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import EvalFrontDoor from ${JSON.stringify(fwd(join(DASH, 'src', 'components', 'EvalFrontDoor.jsx')))}
const scenes = JSON.parse(process.argv[2])
const out = {}
for (const [k, s] of Object.entries(scenes)) {
  const read = { ...s.read, reload() {} }
  out[k] = renderToString(<MemoryRouter initialEntries={[s.at || '/offline-eval']}><EvalFrontDoor read={read} base={s.base || '/offline-eval'} /></MemoryRouter>)
}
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
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs'), JSON.stringify(SCENES)], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    const has = (k, x) => assert.ok(h[k].includes(x), `${k} should include ${x}`)
    const not = (k, x) => assert.ok(!h[k].includes(x), `${k} should not include ${x}`)

    has('loading', 'eval-front-door-loading')
    not('loading', 'eval-front-door-cards')

    // feature off (no database): a plain empty state, no figures, no failed-read wording
    has('off', 'eval-front-door-off'); has('off', 'needs the database')
    not('off', 'eval-front-door-error'); not('off', 'eval-card-datasets')

    // failed read and timeout: an alert with a retry; the sections are named, no figure is stated
    for (const k of ['failed', 'timeout']) {
      has(k, 'eval-front-door-error'); has(k, 'role="alert"'); has(k, 'Try again'); not(k, 'eval-card-datasets'); not(k, 'eval-front-door-start')
    }
    has('timeout', 'longer than the dashboard allows')

    // empty install: Start here with the three steps, the command with a copy button, links to Datasets and Checks
    has('empty', 'eval-front-door-start'); has('empty', 'Start here')
    for (const n of [1, 2, 3]) has('empty', `eval-start-step-${n}`)
    has('empty', 'agentqila eval run --dataset'); has('empty', '>Copy<')
    has('empty', 'href="/offline-eval/datasets#eval-datasets"'); has('empty', 'href="/quality/checks#eval-calibration"')
    not('empty', 'eval-front-door-cards')

    // populated: the primary action, one card per section with its link, the entity links
    has('full', 'eval-front-door-action'); has('full', 'Why this matters and what to do')
    has('full', 'Review 2 drift alerts'); has('full', 'href="/guard/alerts"')
    for (const [id, to] of [['datasets', 'datasets#eval-datasets'], ['setups', 'setups#eval-compare'], ['results', 'results'], ['checks', 'checks#eval-calibration'], ['production', 'results#eval-production']]) {
      has('full', `data-testid="eval-card-${id}"`); has('full', `href="/${to.startsWith('results') || to.startsWith('checks') ? 'quality' : 'offline-eval'}/${to}"`)
    }
    has('full', 'Can you trust the judge?'); has('full', '0 of 1 judge calibrated')
    has('full', 'Last run abcdef12 on faq v3'); has('full', 'faq v3 (50 items)'); has('full', '2 drift alerts (last 7 days)')
    not('full', 'eval-front-door-start')
    assert.equal((h.full.match(/data-testid="eval-card-/g) || []).length, 5)
    // headings are real headings, lists are lists (screen readers)
    assert.ok(/<h3[^>]*>Where each part lives<\/h3>/.test(h.full) && h.full.includes('<ul'))
    assert.ok(!/NaN|undefined|\[object/.test(h.full))

    // an unreadable alert count is said to be unknown in the strip, never shown as zero
    has('unknown', 'eval-front-door-note'); has('unknown', 'Drift alerts are unknown'); not('full', 'eval-front-door-note')

    // no run yet: the action is the command with a copy button, not a link
    has('norun', 'Run an evaluation'); has('norun', 'eval-run-command'); has('norun', '>Copy<'); has('norun', 'No runs yet')

    // under a workspace the section links keep the prefix (and the Alerts link too)
    has('ws', 'href="/w/ws1/quality/checks#eval-calibration"'); has('ws', 'href="/w/ws1/guard/alerts"'); not('ws', 'href="/quality/')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
