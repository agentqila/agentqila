// Pure helpers of Settings > Evaluation > Coverage and the pipeline card: what is sent, when the confirmation shows, which
// overrides may be offered, the plain sentences, and the per-run row for each job state. The server decides every allowance.
import test from 'node:test'
import assert from 'node:assert/strict'
import * as c from './evaluationCoverage.js'
import { coverageView, statusHealthy, statusOutage, statusBacklog, statusOff, runJobs, runJobsSealed } from './evaluationCoverage.fixtures.js'

test('only changed settings are sent, as strings', () => {
  const v = coverageView()
  assert.deepEqual(c.draftChanges(v, { coverage_mode: 'sample', coverage_sample_rate: '10', worker_concurrency: 4 }), { coverage_sample_rate: '10', worker_concurrency: '4' })
  assert.deepEqual(c.draftChanges(v, {}), {})
})

test('Everything asks for confirmation; with no ceiling the confirmation carries the acknowledged estimate', () => {
  const v = coverageView({}, { estimate: { headline: 'About $12.31 per day at current traffic.', usd_per_day: 12.304 } })
  assert.equal(c.needsConfirm(v, { coverage_mode: 'all' }), true)
  assert.equal(c.needsConfirm(v, { coverage_mode: 'budget' }), false)
  assert.equal(c.needsConfirm(coverageView({ coverage_mode: 'all' }), { coverage_sample_rate: '5' }), false)
  assert.deepEqual(c.noCeilingValues(v), { no_ceiling_confirmed: 'on', no_ceiling_ack_usd: '12.31' })
  const lines = c.confirmLines(v, { coverage_mode: 'all', budget_daily_usd: '' })
  assert.ok(lines.find(l => l.k === 'No spend ceiling').t.includes('About $12.31 per day at current traffic.'))
  assert.ok(c.confirmLines(v, { coverage_mode: 'all', budget_daily_usd: '5' }).find(l => l.k === 'Spend ceiling').t.includes('$5.00 a day'))
})

test('overrides: narrower or equal only, written and removed as JSON', () => {
  const v = coverageView()
  assert.deepEqual(c.overrideChoices(v, 'sample'), ['inherit', 'off', 'sample'])
  assert.deepEqual(c.overrideChoices(v, 'all'), ['inherit', 'off', 'sample', 'budget', 'all'])
  assert.deepEqual(c.overrideChoices(v, 'budget'), ['inherit', 'off', 'sample', 'budget'])
  let raw = c.withOverride('{}', 'faithfulness', { coverage: 'sample', sample_rate: '5' })
  assert.deepEqual(JSON.parse(raw), { faithfulness: { coverage: 'sample', sample_rate: 5 } })
  raw = c.withOverride(raw, 'plan_adherence', { coverage: 'off' })
  assert.equal(Object.keys(JSON.parse(raw)).length, 2)
  raw = c.withOverride(raw, 'faithfulness', { coverage: 'inherit', sample_rate: '' })
  assert.deepEqual(JSON.parse(raw), { plan_adherence: { coverage: 'off' } })
})

test('the form says why saving is not offered', () => {
  const v = coverageView()
  assert.match(c.draftProblem(v, { coverage_sample_rate: '0' }), /evaluates nothing/)
  assert.match(c.draftProblem(v, { coverage_mode: 'budget', budget_daily_usd: '', budget_monthly_usd: '' }), /amount per day or per month/)
  assert.match(c.draftProblem(v, { coverage_metrics: '' }), /at least one metric/)
  assert.equal(c.draftProblem(v, { coverage_mode: 'off', coverage_metrics: '' }), '')
})

test('pipeline headline: healthy, paused with the reason, backlog, not running', () => {
  assert.match(c.pipelineHeadline(statusHealthy), /^Healthy: half of the runs are scored within 27 s/)
  assert.equal(c.pipelineTone(statusHealthy), 'ok')
  assert.match(c.pipelineHeadline(statusOutage), /^Paused: Judge outage: http_503 \(6 in a row\)/)
  assert.equal(c.pipelineTone(statusOutage), 'warn')
  assert.match(c.pipelineHeadline(statusBacklog), /^Backlog: the oldest job has waited 21 min/)
  assert.match(c.pipelineHeadline(statusOff), /^Not running: Evaluation judging is metadata/)
  assert.equal(c.ageText(null), '-')
  assert.equal(c.ageText(45), '45 s')
  assert.equal(c.ageText(600), '10 min')
  assert.equal(c.ageText(7200), '2.0 h')
})

test('a run row per selected metric: queued, scored, skipped with the reason, never a silent blank', () => {
  const rows = Object.fromEntries(c.runRows(runJobs, {}).map(r => [r.id, r]))
  assert.deepEqual([rows.answer_relevancy.status, rows.answer_relevancy.score], ['scored', 0.75])
  assert.equal(rows.faithfulness.status, 'queued')
  assert.equal(rows.faithfulness.text, 'Queued')
  assert.equal(rows.completeness.text, 'Queued, retrying (http_503)')
  assert.equal(rows.plan_adherence.text, 'Skipped: not_measurable_no_plan')
  assert.match(rows.context_relevance.text, /^Skipped: too_large/)
  assert.ok(c.runRows(runJobsSealed, {}).every(r => r.status === 'skipped' && r.text.includes('Sealed')))
  const none = c.runRows({ ...runJobs, jobs: [], coverage_mode: 'sample' }, {})
  assert.ok(none.every(r => r.status === 'none' && r.text.includes('Not picked')))
  assert.ok(c.runRows({ ...runJobs, jobs: [], coverage_mode: 'off' }, {})[0].text.includes('coverage is off'))
})
