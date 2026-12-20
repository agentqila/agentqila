import test from 'node:test'
import assert from 'node:assert/strict'
import { decisionsModel, sinceFor, RANGES } from './toolDecisionsView.js'

const D = { total: 10, by_outcome: { approved: 6, denied_rule: 3, failed: 1 }, by_tool: [{ tool: 'Bash', outcome: 'denied_rule', n: 3 }, { tool: 'mcp__x', outcome: 'approved', n: 6 }],
  rejection_rate: 0.3, failed: 1, gap_ms: { p50: 420.4, p95: 5200, requests: 6, label: 'approval + run' } }

test('the model orders outcomes, flags refusals and formats the rates', () => {
  const m = decisionsModel(D)
  assert.deepEqual(m.outcomes.map(o => o.outcome), ['approved', 'denied_rule', 'failed'])
  assert.equal(m.outcomes[1].refused, true)
  assert.equal(m.outcomes[0].share, 0.6)
  assert.equal(m.rate, '30.0%')
  assert.equal(m.gap.p50, '420 ms'); assert.equal(m.gap.p95, '5.2 s')
  assert.equal(m.tools[0].word, 'Denied by a rule')
})

test('an empty or malformed answer: empty flag and no invented figures', () => {
  const e = decisionsModel({ total: 0, by_outcome: {}, by_tool: [], rejection_rate: null, gap_ms: { p50: null, p95: null, requests: 0 }, note: 'none recorded' })
  assert.equal(e.empty, true); assert.equal(e.rate, null); assert.equal(e.gap.p50, null); assert.equal(e.note, 'none recorded')
  assert.equal(decisionsModel(null), null)
  assert.equal(decisionsModel({ error: 'x' }), null)
})

test('sinceFor maps a range id to an ISO instant, 7 days when unknown', () => {
  const now = Date.parse('2026-11-04T00:00:00Z')
  assert.equal(sinceFor('30d', now), '2026-10-05T00:00:00.000Z')
  assert.equal(sinceFor('bogus', now), '2026-10-28T00:00:00.000Z')
  assert.equal(RANGES.length, 3)
})

test('the first-data date and a cut by-tool list are named', () => {
  const m = decisionsModel({ total: 5, by_outcome: { approved: 5 }, by_tool: [{ tool: 'a', outcome: 'approved', n: 5 }], first_at: '2026-10-16T00:05:27+00:00', by_tool_cap: 200, by_tool_truncated: true })
  assert.equal(m.dataSince, 'data starts 2026-10-16')
  assert.equal(m.toolsCut, 'showing top 200')
  assert.equal(decisionsModel({ total: 0, by_outcome: {} }).toolsCut, '')
})
