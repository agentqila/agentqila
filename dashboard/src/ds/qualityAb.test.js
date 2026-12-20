import test from 'node:test'
import assert from 'node:assert/strict'
import * as q from './qualityAb.js'

test('verdicts use plain labels and unknown is not a pass', () => {
  assert.equal(q.verdictText('safe'), 'No loss beyond tolerance shown')
  assert.equal(q.verdictText('not_shown_safe'), 'Quality not shown safe')
  assert.equal(q.verdictText('bogus'), 'Unknown')
  assert.equal(q.verdictTone('loss'), 'bad')
  assert.equal(q.verdictTone('bogus'), 'muted')
})
test('points and intervals never show a missing value as zero', () => {
  assert.equal(q.points(-1.25), '-1.3 points')
  assert.equal(q.points(2), '+2.0 points')
  assert.equal(q.points(null), '—')
  assert.equal(q.interval({ ci_low: -3.04, ci_high: 0.5 }), '-3.0 to 0.5')
  assert.equal(q.interval({}), '—')
})
test('saved per point lost', () => {
  assert.equal(q.savedPerPoint({ tokens_saved_per_point_lost: 1234.4 }), '1,234 tokens saved per point lost')
  assert.equal(q.savedPerPoint({ tokens_saved_per_point_lost: null }), 'no quality lost')
})
test('test runs are hidden unless asked for', () => {
  assert.equal(q.runsUrl(false), '/api/quality-ab/runs')
  assert.equal(q.runsUrl(true), '/api/quality-ab/runs?include_test=true')
  assert.match(q.TEST_RUN_NOTE, /not how good any real model is/)
  assert.ok(q.AGREEMENT_TEXT.too_few_labels && q.CORRELATION_TEXT.heuristic_only)
})

const OPTIONS = {
  levels: ['O1', 'O2'], key_present: true, max_samples: 5, limits: { run_cap_usd: 5, month_cap_usd: 50 },
  families: [{ id: 'sonnet', label: 'Claude Sonnet', available: true, judge_available: true },
    { id: 'haiku', label: 'Claude Haiku', available: false, judge_available: false }],
}
test('the run form starts as an offline test and sends the shaped payload', () => {
  const f = q.defaultForm(OPTIONS)
  assert.deepEqual(f, { levels: ['O1', 'O2'], family: 'stub', k: 3, spendCap: 5, judge: false })
  assert.equal(q.formProblem(f, OPTIONS), '')
  assert.deepEqual(q.runPayload({ ...f, family: 'sonnet', k: '2', spendCap: '1.5', judge: true }),
    { levels: ['O1', 'O2'], family: 'sonnet', k: 2, spend_cap_usd: 1.5, judge: true })
  assert.deepEqual(q.familyChoices(OPTIONS).map(x => x.id), ['stub', 'sonnet', 'haiku'])
})
test('the form refuses early, in plain words, what the server would refuse', () => {
  const f = q.defaultForm(OPTIONS)
  assert.match(q.formProblem({ ...f, levels: [] }, OPTIONS), /at least one/)
  assert.match(q.formProblem({ ...f, family: 'haiku' }, OPTIONS), /not set up/)
  assert.match(q.formProblem({ ...f, k: 0 }, OPTIONS), /1 to 5/)
  assert.match(q.formProblem({ ...f, k: 9 }, OPTIONS), /1 to 5/)
  assert.match(q.formProblem({ ...f, family: 'sonnet', spendCap: 0 }, OPTIONS), /spend cap/)
  assert.equal(q.formProblem({ ...f, family: 'sonnet', judge: true }, OPTIONS), '')
  const noJudge = { ...OPTIONS, families: [{ id: 'sonnet', label: 'S', available: true, judge_available: false }] }
  assert.match(q.formProblem({ ...f, family: 'sonnet', judge: true }, noJudge), /judge needs the harness key/)
})
test('levels toggle in a fixed order', () => {
  assert.deepEqual(q.toggleLevel(['O2'], 'O1'), ['O1', 'O2'])
  assert.deepEqual(q.toggleLevel(['O1', 'O2'], 'O1'), ['O2'])
})
test('the harness budget line is plain and flags a used-up month', () => {
  const b = { run_cap_usd: 5, month_cap_usd: 50, month_spent_usd: 12.5, month_left_usd: 37.5, blocked: false }
  assert.equal(q.budgetText(b), '$12.50 of $50.00 used this month ($37.50 left), at most $5.00 per check.')
  assert.match(q.budgetText({ ...b, month_left_usd: 0, blocked: true }), /used up: new real checks are blocked/)
  assert.equal(q.budgetText(null), 'Budget not available.')
  assert.equal(q.usd(undefined), '-')
})
test('review labels are blind choices posted as the owner', () => {
  assert.deepEqual(q.LABEL_CHOICES.map(c => c.text), ['A is better', 'B is better', 'Tie'])
  assert.deepEqual(q.labelPayload({ id: 'r|t|O1|0' }, 'same'), { pair_id: 'r|t|O1|0', label: 'same', labeller: 'owner' })
  assert.equal(q.queueUrl('a b'), '/api/quality-ab/review-queue?run_id=a%20b')
  assert.deepEqual(q.withoutItem([{ id: 'x' }, { id: 'y' }], 'x'), [{ id: 'y' }])
})
