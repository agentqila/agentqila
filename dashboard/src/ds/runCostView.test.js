import test from 'node:test'
import assert from 'node:assert/strict'
import { costView } from './runCostView.js'
import { fmtUsd, fmtCompressedApprox } from '../runsShared.js'

const data = {
  run: { total_cost_usd: 1.234, cost_usd: 1, cache_misses: 3, miss_cost_usd: 0.2, total_compression_tokens_saved: 1500, total_compression_usd_saved: 0.04, total_compression_approx_requests: 0 },
  cost_split: { input: 0.1, cache_read: 0.2, cache_write: 0.3, output: 0.6 },
  turns: [{ turn_seq: 2, cost_usd: 0.9, cache_misses: 2, requests: 4 }, { turn_seq: 1, cost_usd: 0.334, cache_misses: 1, requests: 2 }],
  cache_health: { status: 'warning', misses: 3, miss_cost: 0.2, top_cause: 'ttl' },
}

test('the cost tab shows the Overview figures: same formatters, same fields', () => {
  const v = costView(data)
  assert.equal(v.tiles[0].value, fmtUsd(1.234)); assert.equal(v.tiles[1].value, '3')
  assert.equal(v.tiles[2].value, `${fmtCompressedApprox(1500, 0)} tok`)
  assert.deepEqual(v.split.map((s) => s.usd), [fmtUsd(0.2), fmtUsd(0.3), fmtUsd(0.1), fmtUsd(0.6)])
  assert.equal(v.split.reduce((a, s) => a + s.pct, 0), 100)
  assert.deepEqual(v.turns.map((t) => [t.turn, t.cost, t.misses]), [[2, fmtUsd(0.9), 2], [1, fmtUsd(0.334), 1]])
  assert.equal(v.cache.misses, 3)
})

test('an answer without the pieces gives empty views, never NaN', () => {
  const v = costView(null)
  assert.equal(v.splitTotal, 0); assert.deepEqual(v.turns, []); assert.ok(v.split.every((s) => s.pct === 0))
})
