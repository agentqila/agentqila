import test from 'node:test'
import assert from 'node:assert/strict'
import { seriesUrl, sparkValues, chartPoints, latest, weightedMean, fmtMs, fmtScore, spanHours } from './series.js'
import { verdict, abExperiment, datasetVariants, runtimeModel, distributionRows, agentRows, EXPERIMENT_ACTIONS } from './evaluationView.js'
import { stageRows, totals, agentRows as compAgents, pageGuide } from './compressionView.js'
import { reliabilityModel, latencyWords } from './reliabilityView.js'

test('series: url is validated, values skip gaps, latest and weighted mean', () => {
  assert.equal(seriesUrl('latency', '7d'), '/api/series?metric=latency&range=7d')
  assert.throws(() => seriesUrl('nope'))
  const s = { points: [{ t: 2, value: 4, n: 1 }, { t: 1, value: 2, n: 3 }, { t: 3 }, null], span_hours: 30 }
  assert.deepEqual(sparkValues(s), [4, 2])
  assert.deepEqual(chartPoints(s).map((p) => p.t), [1, 2, 3])
  assert.equal(latest(s), 2)
  assert.equal(weightedMean(s), (4 * 1 + 2 * 3) / 4)
  assert.equal(spanHours(s), 30)
  assert.equal(spanHours({}), undefined)
  assert.equal(latest({ points: [] }), null)
  assert.equal(weightedMean(null), null)
})

test('series: formatting says needs data / dash, never a zero', () => {
  assert.equal(fmtMs(850), '850 ms')
  assert.equal(fmtMs(2400), '2.4 s')
  assert.equal(fmtMs(null), '—')
  assert.equal(fmtScore(null), 'needs data')
  assert.equal(fmtScore(0.8123), '0.81')
})

test('verdict: not enough data below the sample floor, then no difference, then a side', () => {
  assert.equal(verdict({ mean: 0.9, n: 5 }, { mean: 0.5, n: 50 }), 'not enough data')
  assert.equal(verdict({ mean: null, n: 50 }, { mean: 0.5, n: 50 }), 'not enough data')
  assert.equal(verdict({ mean: 0.8, n: 20 }, { mean: 0.81, n: 20 }), 'no difference')
  assert.equal(verdict({ mean: 0.7, n: 20 }, { mean: 0.8, n: 20 }), 'B better')
  assert.equal(verdict({ mean: 0.9, n: 20 }, { mean: 0.8, n: 20 }), 'A better')
})

test('A/B tests become two variants with a delta and a worded verdict', () => {
  const rows = Array.from({ length: 12 }, () => ({ a_overall: 0.9, b_overall: 0.8, a_time_ms: 100, b_time_ms: 0, a_input_tokens: 50, b_total_tokens: 100 }))
  const e = abExperiment(rows)
  assert.equal(e.n, 12)
  assert.equal(e.variant.n, 12)
  assert.ok(Math.abs(e.delta - 0.1) < 1e-9)
  assert.equal(e.verdict, 'AgentQila on scores higher')
  assert.equal(e.control.latencyMs, null)  // a 0 ms time is 'not recorded', not a zero latency
  assert.equal(abExperiment([]).verdict, 'not enough data')
  assert.equal(abExperiment([]).delta, null)
})

test('dataset runs: control is O0, others carry a delta and verdict', () => {
  const runs = [{ id: 'r0', level: 'O0', aggregate: { avg_quality: 0.9, avg_ratio: 1 } }, { id: 'r2', level: 'O2', aggregate: { avg_quality: 0.7, avg_ratio: 0.5, total_input: 10 } }]
  const v = datasetVariants(runs, 40)
  assert.equal(v[0].verdict, 'control')
  assert.ok(Math.abs(v[1].delta + 0.2) < 1e-9)
  assert.equal(v[1].verdict, 'A better')
  assert.equal(datasetVariants(runs, 3)[1].verdict, 'not enough data')
  assert.equal(datasetVariants([{ id: 'x', level: 'O1', aggregate: {} }], 40)[0].verdict, 'control')
})

test('promote and stop are disabled with a reason while no endpoint exists', () => {
  assert.ok(EXPERIMENT_ACTIONS.every((a) => a.allowed === false && a.reason))
})

test('runtime model: coverage, kinds label, distribution words, agents vs the mean', () => {
  const ev = { scored: 40, calls: 200, coverage_pct: 20, avg_score: 0.7, kinds: { deterministic: 40, judge: 0 },
    distribution: [{ label: '0.0-0.2', count: 2 }, { label: '0.2-0.4', count: 0 }, { label: '0.4-0.6', count: 0 }, { label: '0.6-0.8', count: 10 }, { label: '0.8-1.0', count: 28 }],
    by_agent: [{ agent_id: 'a1', scored: 30, avg_score: 0.6 }, { agent_id: '', scored: 10, avg_score: 0.9 }, { agent_id: 'a3', scored: 5, avg_score: 0.72 }] }
  const m = runtimeModel(ev, [{ agent_id: 'a1' }, { agent_id: 'a1' }])
  assert.match(m.coverage, /scored 40 of 200 calls \(20%\)/)
  assert.match(m.kindsText, /LLM judge: none recorded/)
  assert.match(m.kindsText, /estimates/)
  assert.equal(m.driftAgents, 1)
  assert.equal(m.unscored, 160)
  assert.deepEqual(m.distribution.map((d) => d.share), [5, 0, 0, 25, 70])
  assert.equal(m.distribution[4].word, 'high')
  assert.deepEqual(m.agents.map((a) => a.flag), ['below average', 'above average', 'near average'])
  assert.equal(m.agents[1].agent, '(no agent id)')
  assert.equal(runtimeModel({ scored: 0, calls: 5 }).avg, null)
  assert.equal(runtimeModel({ scored: 0, calls: 5 }).empty, true)
  assert.equal(runtimeModel({ scored: 1, calls: 5 }, null).driftAgents, null)
  assert.equal(runtimeModel(null), null)
  assert.deepEqual(distributionRows(null), [])
  assert.deepEqual(agentRows(null), [])
})

test('compression stages: pipeline order, share of savings, idle stages carry an action', () => {
  const nodes = [
    { id: 'dedup', label: 'Dedup', state: 'ran', ran: 10, acted: 4, tokens_saved: 100, usd_saved: 0.01 },
    { id: 'json_toon', label: 'JSON → TOON', state: 'ran', ran: 10, acted: 6, tokens_saved: 300, usd_saved: 0.03 },
    { id: 'html_extract', label: 'HTML extract', state: 'nothing_eligible', ran: 0, acted: 0, tokens_saved: 0 },
    { id: 'dictionary', label: 'Dictionary', state: 'off', ran: 0, acted: 0, enable: 'set it' },
    { id: 'log_collapse', label: 'Log collapse', state: 'ran', ran: 7, acted: 0, tokens_saved: 0 },
    { id: 'forward', label: 'Forward', state: 'ran', ran: 1, acted: 0 },
  ]
  const rows = stageRows(nodes)
  assert.deepEqual(rows.map((r) => r.id), ['json_toon', 'html_extract', 'log_collapse', 'dictionary', 'dedup'])
  assert.deepEqual(rows.map((r) => r.share), [75, 0, 0, 0, 25])
  assert.equal(rows[1].stateText, 'ran, nothing eligible')
  assert.equal(rows[1].action, null)  // nothing eligible and never ran: not a fault, no action
  assert.equal(rows[2].action.label, 'Review runs where it did not act')
  assert.equal(rows[3].action.label, 'Enable Dictionary')
  const g = pageGuide(rows)
  assert.equal(g.healthy, false)
  assert.equal(g.action.label, 'Enable Dictionary')
  assert.equal(pageGuide(stageRows([{ id: 'dedup', label: 'Dedup', state: 'ran', ran: 3, acted: 3, tokens_saved: 9 }])).healthy, true)
  assert.deepEqual(stageRows(null), [])
})

test('compression totals and per-agent bars', () => {
  assert.deepEqual(totals({ tokens_saved: 5, usd_saved: 0.5, pct_of_input: 12.5, tokens_added: 1, approx_requests: 2 }), { tokens: 5, usd: 0.5, pct: 12.5, added: 1, approx: true })
  assert.equal(totals(null).tokens, 0)
  const r = compAgents([{ agent_id: 'a', requests: 2, tokens_saved: 200, usd_saved: 1 }, { agent_id: '', tokens_saved: 50 }])
  assert.deepEqual(r.map((x) => x.bar), [100, 25])
})

test('reliability: definition-based figures, unrecorded fields say so, no SLO fields', () => {
  const m = reliabilityModel({ requests: 100, failed: 10, ok_pct: 90, error_pct: 10, rate_limited: 4, server_errors: 2, client_errors: 1, unreachable: 3, retries: null, timeouts: null,
    timing: { requests: 80, cc_pre_p50_ms: 12, cc_pre_p95_ms: 30, upstream_p50_ms: 400, upstream_p95_ms: 900 } })
  assert.equal(m.okPct, 90)
  assert.equal(m.retries, 'not recorded')
  assert.equal(m.timeouts, 'not recorded')
  assert.match(m.watch, /10 failed requests: 4 rate limited \(429\), 2 provider errors \(5xx\), 1 refused \(4xx\), 3 unreachable/)
  assert.equal(m.healthy, false)
  assert.equal(m.overhead.upP95, 900)
  assert.equal('budgetBurn' in m, false)
  const ok = reliabilityModel({ requests: 5, failed: 0, ok_pct: 100 })
  assert.equal(ok.healthy, true)
  assert.equal(ok.overhead, null)
  assert.equal(reliabilityModel({ requests: 0, ok_pct: null }).empty, true)
  assert.equal(reliabilityModel(null), null)
  assert.deepEqual(latencyWords([{ t: 1, p50: 1, p95: 2, p99: 3 }, { t: 2, p50: 4, p95: 5, p99: 6 }]), { p50: 4, p95: 5, p99: 6 })
  assert.equal(latencyWords([]), null)
})

import { meanCi, percentiles, abDetail, experimentList, runtimeFlow, basisShares, driftBanner } from './evaluationView.js'

test('evaluation: mean and 95% interval, percentiles, never numbers from nothing', () => {
  assert.deepEqual(meanCi([]), { n: 0, mean: null, ci: null })
  assert.equal(meanCi([0.5]).ci, null)
  const c = meanCi([0.8, 0.9, 1.0])
  assert.ok(Math.abs(c.mean - 0.9) < 1e-9 && c.ci > 0)
  assert.equal(percentiles([]), null)
  assert.deepEqual(percentiles([1, 2, 3, 4, 5, 6, 7, 8, 9, 10]), { p50: 5, p95: 10, p99: 10 })
})

test('evaluation: A/B detail has control first, intervals, latency percentiles and an honest verdict', () => {
  assert.equal(abDetail([]).verdict, 'not enough data')
  const tests = Array.from({ length: 12 }, (_, i) => ({ a_overall: 0.9 + (i % 2) * 0.01, b_overall: 0.7 + (i % 3) * 0.01, a_time_ms: 100 + i, b_time_ms: 90 + i, a_input_tokens: 500, b_total_tokens: 900 }))
  const d = abDetail(tests)
  assert.equal(d.variants[0].control, true)
  assert.equal(d.variants[1].tokens, 500)
  assert.ok(d.variants[1].lat.p95 >= d.variants[1].lat.p50)
  assert.match(d.why, /do not overlap/)
})

test('evaluation: experiment list, flow and drift banner follow the data', () => {
  assert.deepEqual(experimentList([], []), [])
  const l = experimentList([{ a_overall: 1, b_overall: 1 }], [{ id: 'd1', name: 'qa', row_count: 3 }])
  assert.deepEqual(l.map(r => r.id), ['ab', 'ds:d1'])
  assert.equal(l[1].quality, null)
  const f = runtimeFlow({ drifting: false, hasExperiments: false })
  assert.equal(f[0].state, 'No drift now'); assert.equal(f[3].capture, 'eval.flow_rule')
  assert.deepEqual(basisShares({ deterministic: 38, judge: 62 }), { checked: 38, judge: 62 })
  assert.equal(basisShares({}), null)
  assert.equal(driftBanner([]), null)
  assert.deepEqual(driftBanner([{ agent_id: 'a', recent_avg: 0.8, baseline_avg: 0.9 }, { agent_id: 'b', recent_avg: 0.5, baseline_avg: 0.9 }]), { agent: 'b', from: 0.9, to: 0.5, more: 1 })
})

import { eligibleRows, dictionaryTop, QUALITY_BANDS } from './compressionView.js'

test('compression: nothing-eligible rows are ran minus acted; dictionary top is by chars saved', () => {
  assert.deepEqual(eligibleRows([{ id: 'a', label: 'A', ran: 10, acted: 4 }, { id: 'b', label: 'B', ran: 5, acted: 5 }, { id: 'c', label: 'C', ran: 20, acted: 0 }]).map(r => [r.id, r.n]), [['c', 20], ['a', 6]])
  assert.deepEqual(eligibleRows(null), [])
  assert.deepEqual(dictionaryTop({ entries: [{ verbose: 'x', chars_saved: 2 }, { verbose: 'y', chars_saved: 9 }, { verbose: 'z' }] }, 2).map(e => e.verbose), ['y', 'x'])
  assert.equal(QUALITY_BANDS.length, 4)
})
