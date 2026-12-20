import test from 'node:test'
import assert from 'node:assert/strict'
import * as v from './evalView.js'

test('a comparison inside the noise says "within noise", never "no change"', () => {
  assert.equal(v.verdictText('within_noise'), 'Within noise')
  const all = Object.values(v.VERDICT_TEXT).join(' ') + v.comparisonRow({ metric: 'm', verdict: 'within_noise', mean_delta: 0.01, ci_low: -0.05, ci_high: 0.07, paired_n: 20 }).note
  assert.doesNotMatch(all, /no change|unchanged|same/i)
  assert.equal(v.verdictText('too_few'), 'Too few pairs to say')
  assert.equal(v.verdictText('nonsense'), 'Unknown')
  assert.equal(v.verdictTone('worse'), 'bad')
  assert.equal(v.verdictTone('better'), 'ok')
})

test('a comparison row names unpaired and unscored items and shows signed numbers', () => {
  const r = v.comparisonRow({ metric: 'answer_correctness', verdict: 'worse', mean_delta: -0.1234, ci_low: -0.2, ci_high: -0.05, paired_n: 18, only_base: 1, only_cand: 2, unscored_pairs: 3 })
  assert.equal(r.delta, '-0.123')
  assert.equal(r.ci, '-0.200 to -0.050')
  assert.match(r.note, /3 item\(s\) were in only one run/)
  assert.match(r.note, /3 pair\(s\) could not be scored/)
  assert.equal(v.signed(0.5), '+0.500')
})

test('a judged score says who judged it and under which rubric; checks and estimates are labelled for what they are', () => {
  assert.equal(v.judgedLabel({ judge_model: 'claude-haiku', rubric_id: 'answer_correctness', rubric_version: 2 }), 'judged by claude-haiku, rubric answer_correctness v2')
  assert.match(v.judgedLabel({ judge_model: 'reference_check' }), /mechanical comparison/)
  assert.match(v.judgedLabel({ judge_model: 'retrieval_ids' }), /retrieved chunk ids/)
  assert.match(v.judgedLabel({}), /no judge was used/)
  assert.equal(v.runLabel({ judge_model: 'm', judge_provider: 'openai' }), 'judged by m (openai)')
  assert.match(v.runLabel({ judge_model: '' }), /reference checks only/)
  assert.equal(v.cbeRows({ cbe_estimate: [{ agent: 'a', mean: 0.8, n: 3 }] })[0].label, 'estimate')
  assert.equal(v.productionRows({ groups: [{ client: 'codex', agent: 'a', metric: 'm', mean: 0.5, ci_low: 0.4, ci_high: 0.6, n: 5 }] })[0].label, 'judged')
})

test('an uncalibrated judge shows the label count and "not yet calibrated"', () => {
  const t = v.calibrationText({ status: 'too_few_labels', n: 12, raw_agreement: 0.75, kappa: 0.5 })
  assert.match(t, /^Not yet calibrated: 12 of 30 labels needed/)
  assert.match(v.calibrationText({ status: 'too_few_labels', n: 0, raw_agreement: null, kappa: null }), /0 of 30 labels needed \(raw agreement —, kappa —\)/)
  assert.match(v.calibrationText({ status: 'too_few_labels', n: 3 }, { min_labels: 50 }), /3 of 50 labels/)
  assert.match(v.calibrationText({ status: 'judge_ok', n: 40, raw_agreement: 0.9, kappa: 0.8 }), /^Calibrated: raw agreement 90%, kappa 0.80 \(40 labels\)/)
  assert.match(v.calibrationText({ status: 'needs_human_review', n: 40, raw_agreement: 0.5, kappa: 0.1 }), /kappa is below 0.6/)
  assert.match(v.calibrationText({ status: 'needs_human_review', n: 40, raw_agreement: 1, kappa: null, kappa_reason: 'no_variation' }), /same label, so kappa is undefined/)
  assert.equal(v.uncalibrated(), 'Not yet calibrated: 0 of 30 labels needed')
  assert.equal(v.calibrationTone('judge_ok'), 'ok')
  assert.equal(v.calibrationTone('too_few_labels'), 'muted')
})

test('the cost line names the budget that was charged and labels unpriced calls as unmetered', () => {
  const l = v.costLine({ spend_usd: 0.0123, cap_usd: 5, charged_to: 'the eval budget line (CC_EVAL_RUN_CAP_USD)', unmetered_calls: 0 })
  assert.match(l, /Spent \$0\.0123 of a \$5\.00 cap; charged to: the eval budget line/)
  assert.doesNotMatch(l, /unmetered/)
  assert.match(v.costLine({ spend_usd: 0, cap_usd: 1, charged_to: 'x', unmetered_calls: 4 }), /4 judge call\(s\) had no price, so their cost is unknown \(unmetered\)/)
  assert.equal(v.costLine(null), '')
  assert.match(v.statusText('capped'), /partial results/)
})

test('a missing score is "not measurable", never 0', () => {
  for (const x of [null, undefined, NaN, '0.5', {}]) assert.equal(v.score(x), v.NOT_MEASURABLE)
  assert.equal(v.score(0), '0.000')
  const r = v.aggregateRow({ metric: 'm', n: 0, unscored: 4, mean: null, ci_low: null, ci_high: null, pass_rate: null })
  assert.equal(r.mean, 'not measurable')
  assert.equal(r.ci, '—')
  assert.match(r.note, /Nothing was scored/)
  assert.match(v.aggregateRow({ metric: 'm', n: 5, unscored: 2, mean: 0.5, ci_low: 0.4, ci_high: 0.6, pass_rate: 0.6 }).note, /2 could not be scored and are not in the mean/)
  assert.equal(v.usd(null), '—')
})

test('the gate text names why it failed', () => {
  assert.equal(v.gateText({ pass: true, reasons: [{ blocking: false, message: 'drop within noise' }] }), 'Gate passed')
  assert.match(v.gateText({ pass: false, reasons: [{ blocking: true, message: 'm: mean 0.400 below 0.8' }, { blocking: false, message: 'note' }] }), /^Gate failed: m: mean 0\.400 below 0\.8$/)
})

test('the client filter lives in ?clients= and round-trips, with the unknown client spelled out', () => {
  assert.deepEqual(v.clientsFromSearch('?clients=codex,claude_code,codex&x=1'), ['codex', 'claude_code'])
  assert.deepEqual(v.clientsFromSearch(''), [])
  assert.deepEqual(v.clientsFromSearch('?clients='), [])
  assert.equal(v.clientsToSearch('?x=1', ['codex', '(unknown)']), '?x=1&clients=codex%2C%28unknown%29')
  assert.equal(v.clientsToSearch('?clients=a', []), '')
  assert.equal(v.clientsToSearch('?clients=a&x=1', []), '?x=1')
  assert.equal(v.productionUrl({ clients: ['codex', 'claude_code'], hours: 48 }), '/api/eval/production?clients=codex%2Cclaude_code&hours=48')
  assert.equal(v.productionUrl(), '/api/eval/production?hours=24')
  assert.match(v.clientFilterNote({ error: 'client_filter_unavailable' }), /cannot filter by client yet/)
  assert.equal(v.clientFilterNote({ error: 'other' }), '')
})

test('production rows keep the unknown client visible and the per-client counts add up', () => {
  const data = { groups: [{ client: '', agent: '', metric: 'm', mean: 0.7, ci_low: null, ci_high: null, n: 3 }], rows_per_client: { codex: 7, '': 3 } }
  const rows = v.productionRows(data)
  assert.equal(rows[0].client, '(unknown)')
  assert.equal(rows[0].agent, '(none)')
  assert.equal(rows[0].ci, '—')
  assert.equal(v.partitionNote(data), '10 judged score(s): codex 7, (unknown) 3')
  assert.match(v.partitionNote({ rows_per_client: {} }), /No judged production scores/)
})

test('dataset helpers group versions and build an import request', () => {
  const g = v.datasetGroups([{ name: 'a', version: 'v-1' }, { name: 'b', version: 'v-3' }, { name: 'a', version: 'v-2' }])
  assert.deepEqual(g.map(x => [x.name, x.versions.length, x.latest.version]), [['a', 2, 'v-2'], ['b', 1, 'v-3']])
  assert.equal(v.shortHash('0123456789abcdef'), '0123456789ab')
  assert.equal(v.shortHash(''), '—')
  assert.deepEqual(v.importBody('d', '[{"question":"q"}]', 'ragas'), { body: { name: 'd', format: 'ragas', rows: [{ question: 'q' }] } })
  assert.deepEqual(v.importBody('d', '{"question":"q"}\n{"question":"r"}', ''), { body: { name: 'd', format: 'auto', jsonl: '{"question":"q"}\n{"question":"r"}' } })
  assert.match(v.importBody('', '[]').error, /name/)
  assert.match(v.importBody('d', '').error, /Paste/)
  assert.match(v.importBody('d', '[{bad').error, /not valid JSON/)
  assert.equal(v.compareUrl('a b', 'c'), '/api/eval/compare?base=a%20b&cand=c')
})

test('a CBE comparison that timed out says unavailable; an answered one says nothing', () => {
  assert.match(v.cbeNote({ cbe_status: 'unavailable' }), /unavailable/i)
  assert.equal(v.cbeNote({ cbe_status: 'ok' }), '')
  assert.equal(v.cbeNote(null), '')
})
