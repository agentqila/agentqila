import test from 'node:test'
import assert from 'node:assert/strict'
import * as g from './evalGate.js'

const res = {
  verdict: 'regressed', exit_code: 1,
  candidate: { run_id: 'run-cand', dataset_name: 'golden' },
  metrics: [
    { metric: 'trajectory_match', verdict: 'regressed', reason: 'significant_drop', base_mean: 1, cand_mean: 0.847, delta: -0.153, ci_low: -0.241, ci_high: -0.082, paired_n: 20,
      regressed_items: [{ item_id: 's09', delta: -1, reason: 'pass_to_fail' }, { item_id: 's05', delta: -0.4, reason: 'score_drop' }], regressed_items_total: 12 },
    { metric: 'answer', verdict: 'not_comparable', reason: 'judge_changed', base_mean: 0.8, cand_mean: 0.8, delta: null, ci_low: null, ci_high: null, paired_n: 0, regressed_items: [] },
  ],
  reasons: [{ metric: 'trajectory_match', code: 'regressed', message: 'x', blocking: true }, { metric: 'a', code: 'too_few_items', message: 'n', blocking: false }],
}

test('every verdict has a shape AND a word, so colour is never the only cue', () => {
  for (const v of ['improved', 'unchanged', 'regressed', 'not_enough_data', 'not_comparable']) {
    const b = g.verdictBadge(v)
    assert.ok(b.shape && b.label && b.tone, v)
  }
  const shapes = new Set(Object.values(g.VERDICT).map(b => b.shape))
  assert.equal(shapes.size, 5)
  assert.equal(g.verdictBadge('nope').label, 'Unknown')
})

test('overall banner text names the outcome', () => {
  assert.equal(g.overallBadge('pass').label, 'Gate passed')
  assert.match(g.overallBadge('regressed').label, /failed: regressed/)
  assert.match(g.overallBadge('capped').label, /capped/)
})

test('metric rows format numbers; a missing number is not 0', () => {
  const [a, b] = res.metrics.map(g.metricRow)
  assert.equal(a.delta, '-0.153'); assert.equal(a.ci, '-0.241 to -0.082'); assert.equal(a.pairs, 20)
  assert.match(a.why, /larger than chance/)
  assert.notEqual(b.delta, '0.000'); assert.equal(b.ci, '—'); assert.match(b.why, /judge model or rubric/)
})

test('regressed items: ids with plain reasons, and the number not shown yet', () => {
  const [grp] = g.regressedGroups(res)
  assert.equal(grp.metric, 'trajectory_match'); assert.equal(grp.total, 12); assert.equal(grp.more, 10)
  assert.deepEqual(grp.items.map(i => i.id), ['s09', 's05']); assert.equal(grp.items[0].why, 'was passing, now failing')
  assert.equal(g.regressedGroups({ metrics: [{ metric: 'x', regressed_items: [] }] }).length, 0)
})

test('only blocking reasons are listed as why the gate failed', () => {
  assert.deepEqual(g.blockingReasons(res).map(r => r.code), ['regressed'])
})

test('requests: pinned is the default baseline, formats map to the download urls, names are encoded', () => {
  assert.deepEqual(g.gateBody({ dataset: 'd', candidate: 'r1' }), { dataset: 'd', target: 'default', baseline: 'pinned', candidate: 'r1' })
  assert.equal(g.gateUrl('json'), '/api/eval/gate'); assert.equal(g.gateUrl('markdown'), '/api/eval/gate?format=markdown')
  assert.equal(g.baselineUrl('a b'), '/api/eval/baseline?dataset=a%20b&target=default')
  assert.deepEqual(g.pinBody({ dataset: 'd', runId: 'r' }), { dataset: 'd', target: 'default', run_id: 'r' })
  assert.equal(g.itemHref(res, 'run-cand', 's09'), '?dataset=golden&candidate=run-cand&item=s09#eval-compare')
})

test('Pin as baseline says why it is unavailable, in words', () => {
  const runs = [{ run_id: 'a', status: 'complete' }, { run_id: 'b', status: 'capped' }]
  assert.match(g.pinBlock({ candidate: '', runs, pin: null, dataset: 'd' }), /choose/)
  assert.match(g.pinBlock({ candidate: 'b', runs, pin: null, dataset: 'd' }), /complete run/)
  assert.match(g.pinBlock({ candidate: 'a', runs, pin: { run_id: 'a' }, dataset: 'd' }), /already/)
  assert.equal(g.pinBlock({ candidate: 'a', runs, pin: { run_id: 'z' }, dataset: 'd' }), '')
  assert.match(g.pinError(403), /admin/)
})

test('datasets and runs of the select lists skip production runs', () => {
  const runs = [{ run_id: 'r1', dataset_name: 'b' }, { run_id: 'prod-2026-11-18-x', dataset_name: 'b' }, { run_id: 'r2', dataset_name: 'a' }]
  assert.deepEqual(g.datasetNames(runs), ['a', 'b']); assert.deepEqual(g.runsOf(runs, 'b').map(r => r.run_id), ['r1'])
  assert.match(g.pinLine(null), /No baseline is pinned/)
})
