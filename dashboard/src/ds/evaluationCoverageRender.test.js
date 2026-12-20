// Render test of the Coverage section, the Pipeline card and the run's evaluation table: every mode shows its own controls, the
// confirmation says what it costs, an outage shows its reason, and each job state reads as queued / scored / skipped: reason.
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

test('coverage modes, confirmation, pipeline states and the run table render what the server said', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-coverage-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import CoverageSettings from ${P('components', 'ds', 'CoverageSettings.jsx')}
import PipelineStatus from ${P('components', 'ds', 'PipelineStatus.jsx')}
import RunEvaluationJobs from ${P('components', 'run', 'RunEvaluationJobs.jsx')}
import * as f from ${P('ds', 'evaluationCoverage.fixtures.js')}
const cov = (over, extra, draft, confirm) => renderToString(<CoverageSettings initial={{ view: f.coverageView(over, extra), draft, confirm }} />)
console.log('@@' + JSON.stringify({
  off: cov({ coverage_mode: 'off' }),
  sample: cov({ coverage_mode: 'sample', coverage_sample_rate: '10' }),
  budget: cov({ coverage_mode: 'budget', budget_daily_usd: '2', budget_monthly_usd: '40', budget_priority: 'failures_first' }),
  all: cov({ coverage_mode: 'all', budget_daily_usd: '' }),
  confirm: cov({}, { estimate: { headline: 'About $12.31 per day at current traffic.', usd_per_day: 12.3 } }, { coverage_mode: 'all', budget_daily_usd: '' }, true),
  refused: cov({}, { errors: ['faithfulness: sample rate 20% is above the workspace sample rate 10%; a metric can only be narrowed.'] }, { coverage_sample_rate: '10' }),
  noCeiling: cov({}, { errors: ['Evaluating every run needs a spend ceiling (per day or per month), or an explicit confirmation to run without one after reading the estimate.'] }, { coverage_mode: 'all', budget_daily_usd: '' }),
  readonly: cov({ coverage_mode: 'sample' }, { can_edit: false }),
  healthy: renderToString(<PipelineStatus canEdit initial={f.statusHealthy} poll={0} />),
  outage: renderToString(<PipelineStatus canEdit initial={f.statusOutage} poll={0} />),
  backlog: renderToString(<PipelineStatus canEdit={false} initial={f.statusBacklog} poll={0} />),
  notRunning: renderToString(<PipelineStatus canEdit initial={f.statusOff} poll={0} />),
  run: renderToString(<MemoryRouter><RunEvaluationJobs runId="run_8f2a" initial={f.runJobs} poll={0} /></MemoryRouter>),
  runSealed: renderToString(<MemoryRouter><RunEvaluationJobs runId="run_8f2a" initial={f.runJobsSealed} poll={0} /></MemoryRouter>),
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
    for (const k of Object.keys(h)) h[k] = h[k].replace(/<!-- -->/g, '') // React's text separators
    // every fixed-set field is a select, not typing
    assert.ok(h.sample.includes('aria-label="Coverage mode"') && /<select[^>]*aria-label="Coverage mode"/.test(h.sample))
    assert.ok(h.budget.includes('aria-label="Budget priority"') && h.budget.includes('Failed runs first'))
    // off: no controls beyond the mode, and nothing is spent
    assert.ok(h.off.includes('Nothing is evaluated, so nothing is spent.') && !h.off.includes('data-testid="sample-controls"') && !h.off.includes('data-testid="budget-controls"'))
    // sample: rate, per-agent minimum and failed-run option; a metric override cannot offer Everything
    assert.ok(h.sample.includes('data-testid="sample-controls"') && h.sample.includes('aria-label="Minimum per agent"') && h.sample.includes('aria-label="Always include failed runs"'))
    assert.equal(h.sample.split('>Everything<').length - 1, 1) // only the mode select offers it; no metric row can be wider than the workspace
    assert.ok(h.all.split('>Everything<').length - 1 > 1)
    // budget: amounts and priority, no sample controls
    assert.ok(h.budget.includes('Budget per day, USD') && h.budget.includes('value="2"') && !h.budget.includes('data-testid="sample-controls"'))
    // all with no ceiling: the form says so and the metric table lists the evidence each metric needs
    assert.ok(h.all.includes('Needs a ceiling or a confirmation') && h.all.includes('retrieved context') && h.all.includes('a stored plan') && h.all.includes('Groundedness'))
    assert.ok(h.all.includes('About $0.42 per day at current traffic.') && h.all.includes('never billed at a higher tier'))
    // the refusal reason is shown verbatim and Save stays off
    assert.ok(h.refused.includes('a metric can only be narrowed') && /<button[^>]*disabled=""[^>]*>Save coverage/.test(h.refused))
    assert.ok(h.noCeiling.includes('data-testid="ask-confirm"') && !h.noCeiling.includes('data-testid="refusals"') && !/<button[^>]*disabled=""[^>]*>Save coverage/.test(h.noCeiling))
    // confirmation: the estimate and the no-ceiling warning
    assert.ok(h.confirm.includes('data-testid="coverage-confirm"') && h.confirm.includes('About $12.31 per day') && h.confirm.includes('No spend ceiling') && h.confirm.includes('I have read the estimate: no ceiling'))
    assert.ok(/<select[^>]*disabled=""[^>]*aria-label="Coverage mode"|<select[^>]*aria-label="Coverage mode"[^>]*disabled=""/.test(h.readonly) && h.readonly.includes('needs workspace admin'))
    // pipeline: healthy, outage with the reason and the retry count, backlog, not running
    assert.ok(h.healthy.includes('Healthy: half of the runs are scored within 27 s') && h.healthy.includes('Workers: running') && /<button[^>]*disabled=""[^>]*>Retry failed/.test(h.healthy))
    assert.ok(h.outage.includes('Paused: Judge outage: http_503 (6 in a row)') && h.outage.includes('Workers: paused') && h.outage.includes('Retry failed (6)') && !/<button[^>]*disabled=""[^>]*>Retry failed/.test(h.outage))
    assert.ok(h.backlog.includes('Backlog: the oldest job has waited 21 min') && h.backlog.includes('595') && h.backlog.includes('Backlog</td>') && /<button[^>]*disabled=""[^>]*>Retry failed/.test(h.backlog))
    assert.ok(h.backlog.includes('$4.9700 of $5.00 a day') && h.backlog.includes('310 for budget'))
    assert.ok(h.notRunning.includes('Not running: Evaluation judging is metadata'))
    // run: queued, scored with the score, skipped with the reason
    assert.ok(h.run.includes('data-status="scored"') && h.run.includes('0.75') && h.run.includes('Queued, retrying (http_503)') && h.run.includes('Skipped: not_measurable_no_plan') && h.run.includes('Skipped: too_large'))
    assert.ok(h.run.includes('?tab=trace&amp;view=spans&amp;score=')) // a scored row links to the spans behind its score
    assert.ok(h.runSealed.includes('Skipped: Sealed privacy mode never sends content to a judge.') && !h.runSealed.includes('data-status="scored"'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
