import { test } from 'node:test'
import assert from 'node:assert/strict'
import { evaluationTile, observabilityTile, ms } from './overviewTiles.js'

test('evaluation tile shows coverage beside the average and marks it an estimate', () => {
  const t = evaluationTile({ avg_score: 0.8123, scored: 40, calls: 200, coverage_pct: 20, drift_agents: 2, state: 'act', watch: 'open alerts' })
  assert.equal(t.value, '81 / 100')
  assert.match(t.sub, /scored 40 of 200 LLM calls \(20%\)/)
  assert.match(t.sub, /2 drift alerts/)
  assert.match(t.sub, /estimate/)
  assert.deepEqual([t.state, t.to, t.watch], ['act', '/quality/results', 'open alerts'])
})

test('evaluation tile with nothing scored says needs data and not scored', () => {
  const t = evaluationTile({ avg_score: null, scored: 0, calls: 12, coverage_pct: 0, drift_agents: null })
  assert.equal(t.value, 'needs data')
  assert.equal(t.state, 'needs_data')
  assert.match(t.sub, /not scored/)
  assert.equal(evaluationTile(undefined), null)
})

test('drift unknown is stated, not shown as no alert', () => {
  assert.match(evaluationTile({ avg_score: 0.9, scored: 5, calls: 5, coverage_pct: 100, drift_agents: null }).sub, /drift not checked/)
  assert.match(evaluationTile({ avg_score: 0.9, scored: 5, calls: 5, coverage_pct: 100, drift_agents: 0 }).sub, /no drift alert/)
})

test('observability tile formats ok share and latency percentiles, links to runs', () => {
  const t = observabilityTile({ requests: 200, errors: 5, ok_pct: 97.5, p50_ms: 800, p95_ms: 2401, p99_ms: 12000, state: 'watch', watch: 'x' })
  assert.equal(t.value, '97.5% ok')
  assert.match(t.sub, /p95 2\.4 s · p50 800 ms · p99 12 s/)
  assert.deepEqual([t.state, t.to], ['watch', '/quality/reliability'])
})

test('observability tile without requests or latency', () => {
  const t = observabilityTile({ requests: 0, errors: 0, ok_pct: null, p95_ms: null })
  assert.equal(t.value, 'needs data')
  assert.match(t.sub, /no latency recorded/)
  assert.equal(ms(null), '—')
})
