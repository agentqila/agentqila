import test from 'node:test'
import assert from 'node:assert/strict'
import { modelNames, modelsTitle, statusTone, statusSegments, ratioShort, topGroup, topGroupLine, fmtCompact, kpiSubs } from './runSummary.js'

const text = (segs) => segs.map((s) => s.text).join('')

test('model names drop the call counts, which stay in the tooltip', () => {
  const l = [{ model: 'claude-sonnet-5-5', requests: 3507 }, { model: 'claude-opus-5-5', requests: 899 }]
  assert.equal(modelNames(l), 'sonnet-5-5, opus-5-5')
  assert.match(modelsTitle(l), /sonnet-5-5 ×3,507/)
  assert.equal(modelNames([], 'x'), 'x')
})

test('status tone follows the guard state reported by the API', () => {
  assert.equal(statusTone(null), 'neutral')
  assert.equal(statusTone({ warnings: 0, blocks: 0 }), 'neutral')
  assert.equal(statusTone({ warnings: 3, blocks: 0 }), 'amber')
  assert.equal(statusTone({ warnings: 3, blocks: 1 }), 'red')
  assert.equal(statusTone({ warnings: 0, blocks: 0, stopped: true }), 'red')
})

test('status sentence uses only fields present', () => {
  const run = { total_cost_usd: 278.91, duration_s: 81 * 3600 + 42 * 60, cache_misses: 10, miss_cost_usd: 11.62 }
  assert.equal(text(statusSegments(run, { warnings: 177, blocks: 0 })), '$278.91 over 81h 42m. 177 warnings, none blocking. Real cache misses: 10 ($11.62).')
  assert.equal(text(statusSegments({ total_cost_usd: 1 }, null)), '$1.00.')
  assert.equal(text(statusSegments({ total_cost_usd: 1, cache_misses: 0 }, { warnings: 1, blocks: 2 })), '$1.00. 1 warning, 2 blocks.')
  assert.ok(!/cache/.test(text(statusSegments({ total_cost_usd: 1 }, { warnings: 0, blocks: 0 }))))
})

test('ratio text and top group', () => {
  assert.equal(ratioShort({ ratio: 14 }, '$20'), '14x the $20 warn')
  assert.equal(ratioShort(null, '$20'), '')
  const gs = [{ action: 'warn', count: 5 }, { action: 'warn', count: 126, title: 'H', predicted: true, last: 'z' }, { action: 'block', count: 1, title: 'B' }]
  assert.equal(topGroup(gs).title, 'B')
  assert.equal(topGroup(gs.slice(0, 2)).count, 126)
  assert.equal(topGroup([]), null)
  assert.deepEqual(topGroupLine(gs[1]), { block: false, title: 'H', count: 126, predicted: true, last: 'z' })
})

test('compact numbers and one-line KPI subs', () => {
  assert.equal(fmtCompact(135e6), '135M')
  assert.equal(fmtCompact(1.234e6), '1.2M')
  assert.equal(fmtCompact(387000), '387K')
  assert.equal(fmtCompact(950), '950')
  const k = kpiSubs({ total_cost_usd: 278.91, cost_usd: 31, input_tokens: 1e6, cache_read_tokens: 134e6, cache_write_tokens: 0, output_tokens: 387000, subagents: 73 })
  assert.equal(k.cost.sub, 'this agent $31.00 · subagents $247.91')
  assert.equal(k.requests.sub, '135M in · 387K out')
  assert.equal(k.turns.sub, '73 subagents')
})
