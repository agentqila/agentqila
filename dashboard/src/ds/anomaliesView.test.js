import test from 'node:test'
import assert from 'node:assert/strict'
import { CRITICALITY, LADDER_STEPS, filterCounts, headline, candidateRuns, AGENT_STATES, RESPONSE_HOME } from './anomaliesView.js'

test('anomalies: vocabulary is fixed and has no numbers', () => {
  assert.deepEqual(CRITICALITY.map(c => c.level), ['Low', 'Medium', 'High', 'Critical'])
  assert.equal(LADDER_STEPS.length, 3)
  assert.deepEqual(AGENT_STATES.map(s => s.id), ['watching', 'suspected', 'confirmed'])
})

test('anomalies: with detection off the headline says so and every count is zero', () => {
  assert.match(headline([], false), /not enabled/)
  assert.ok(filterCounts([]).every(f => f.count === 0))
  assert.equal(filterCounts([{ status: 'paused' }, { status: 'watching' }]).find(f => f.id === 'all').count, 2)
})

test('anomalies: candidate runs are ranked, capped, and need a positive value', () => {
  const runs = [{ run_id: 'a', turns: 5, total_cost_usd: 0 }, { run_id: 'b', turns: 50, total_cost_usd: 3 }, { run_id: 'c', turns: 0, total_cost_usd: 9 }, null, {}]
  const c = candidateRuns(runs, 2)
  assert.deepEqual(c.byTurns.map(r => r.run_id), ['b', 'a'])
  assert.deepEqual(c.byCost.map(r => r.run_id), ['c', 'b'])
  assert.equal(c.total, 3)
  assert.deepEqual(candidateRuns(undefined), { byTurns: [], byCost: [], total: 0 })
})

test('anomalies: response actions point to Incidents instead of dead buttons', () => {
  assert.equal(RESPONSE_HOME.to, '/incidents')
  assert.match(RESPONSE_HOME.text, /Detection and response live on the Incidents page/)
})
