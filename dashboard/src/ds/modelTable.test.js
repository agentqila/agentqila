import test from 'node:test'
import assert from 'node:assert/strict'
import { modelRows } from './modelTable.js'

const base = { input_tokens: 1200, output_tokens: 3400000, cache_read_tokens: 2500, cache_write_tokens: 0, timed_requests: 1 }
const models = [
  { ...base, model: 'sonnet-5-5', requests: 444, cost: 10.98, cache_savings: 83.71, share: 0.5545, concentrated: false, unpriced: false, cache_hit_rate: 0.9, avg_cost_per_call: 0.0247, savings_note: null, p50_ms: 1500, p95_ms: 12000 },
  { ...base, model: 'opus-5-5', requests: 147, cost: 8.48, cache_savings: 57.62, share: 0.4282, concentrated: false, unpriced: false, cache_hit_rate: 0.8, avg_cost_per_call: 0.0577, savings_note: null, p50_ms: null, p95_ms: null, timed_requests: 0 },
  { ...base, model: 'gpt-6.1-sol', requests: 7, cost: 0, cache_savings: 0, share: null, concentrated: false, unpriced: true, cache_hit_rate: 0, avg_cost_per_call: null, savings_note: null, p50_ms: 800, p95_ms: 900 },
  { ...base, model: 'sonnet-5', requests: 1, cost: 0.26, cache_savings: -0.13, share: 0.013, concentrated: false, unpriced: false, cache_hit_rate: 0, avg_cost_per_call: 0.26, savings_note: 'cache written but never read', p50_ms: 100, p95_ms: 100 },
  { ...base, model: 'big-one', requests: 900, cost: 30, cache_savings: 5, share: 0.82, concentrated: true, unpriced: false, cache_hit_rate: 0.5, avg_cost_per_call: 0.0333, savings_note: null, p50_ms: 900, p95_ms: 4000 },
  { ...base, model: 'half-priced', requests: 10, cost: 0.6, cache_savings: 0, share: 0.02, concentrated: false, unpriced: false, unpriced_requests: 4, cache_hit_rate: 0, avg_cost_per_call: 0.1, savings_note: null, p50_ms: 10, p95_ms: 20 },
]
const rows = modelRows(models)
const by = n => rows.find(r => r.model === n)

test('priced model: spend, share, calls, avg cost, savings', () => {
  const r = by('sonnet-5-5')
  assert.equal(r.spent, '$10.98'); assert.equal(r.share, '55.5%'); assert.equal(r.calls, '444')
  assert.equal(r.savings, '$83.71'); assert.equal(r.flag, ''); assert.equal(r.unpriced, false)
  assert.equal(r.hitRate, '90%'); assert.equal(r.avgCost, '$0.0247')
  assert.equal(r.p50, '1.5s'); assert.equal(r.p95, '12.0s')
  assert.equal(r.tokens.output, '3.4M'); assert.equal(r.tokens.input, '1K')
})
test('unpriced model shows the word, not $0.00', () => {
  const r = by('gpt-6.1-sol')
  assert.equal(r.spent, 'unpriced'); assert.equal(r.share, '—'); assert.equal(r.avgCost, '—'); assert.equal(r.unpriced, true)
})
test('negative savings are signed and explained', () => {
  const r = by('sonnet-5')
  assert.equal(r.savings, '-$0.13'); assert.equal(r.savingsNote, 'cache written but never read')
  assert.equal(by('opus-5-5').savingsNote, '')
})
test('concentration flag carries its title and accessible text', () => {
  const r = by('big-one')
  assert.ok(r.flag); assert.equal(r.spentTitle, 'over 60% of spend on one model')
  assert.match(r.flagSr, /over 60% of spend on one model/)
  assert.equal(by('opus-5-5').spentTitle, ''); assert.equal(by('opus-5-5').flagSr, '')
  assert.equal(by('sonnet-5').flag, '')  // a 1.3% model is not flagged
})
test('a share above 0.6 without the backend verdict is not flagged (no threshold in JS)', () => {
  const r = modelRows([{ model: 'x', requests: 1, cost: 1, share: 0.9 }])[0]
  assert.equal(r.flag, ''); assert.equal(r.spentTitle, '')
})
test('savings note has screen-reader text and a tone', () => {
  const r = by('sonnet-5')
  assert.match(r.savingsSr, /cache written but never read/); assert.equal(r.savingsTone, 'warn')
  assert.equal(by('opus-5-5').savingsSr, ''); assert.equal(by('opus-5-5').savingsTone, 'good')
  assert.equal(by('gpt-6.1-sol').savingsTone, 'neutral')
})
test('a partly unpriced model is hinted', () => {
  assert.equal(by('half-priced').partlyUnpriced, '4 of 10 calls unpriced')
  assert.equal(by('sonnet-5-5').partlyUnpriced, ''); assert.equal(by('gpt-6.1-sol').partlyUnpriced, '')
})
test('keys are unique even for repeated model names', () => {
  const k = modelRows([{ model: 'a' }, { model: 'a' }]).map(r => r.key)
  assert.notEqual(k[0], k[1])
})
test('rows from an old core (no new fields) show "—", never 0% or "not recorded"', () => {
  const r = modelRows([{ model: 'old', requests: 5, cost: 1.5, cache_savings: 0.2, input_tokens: 10, output_tokens: 5,
    cache_read_tokens: 0, cache_write_tokens: 0, unpriced_requests: 0, priced: true }])[0]
  assert.equal(r.hitRate, '—'); assert.equal(r.avgCost, '—'); assert.equal(r.share, '—')
  assert.equal(r.p50, '—'); assert.equal(r.p95, '—'); assert.equal(r.latency, '—')
  assert.equal(r.flag, ''); assert.equal(r.unpriced, false); assert.equal(r.spent, '$1.50')
  const u = modelRows([{ model: 'oldu', requests: 2, cost: 0, priced: false, unpriced_requests: 2 }])[0]
  assert.equal(u.unpriced, true); assert.equal(u.spent, 'unpriced')
})
test('untimed model shows "not recorded" once; timed shows both percentiles; full token numbers exposed', () => {
  assert.equal(by('opus-5-5').latency, 'not recorded')
  assert.equal(by('sonnet-5-5').latency, '1.5s / 12.0s')
  assert.equal(by('opus-5-5').p50, 'not recorded'); assert.equal(by('opus-5-5').p95, 'not recorded')
  assert.match(by('sonnet-5-5').tokens.title, /out 3,400,000/)
})
test('empty / null input and unnamed model', () => {
  assert.deepEqual(modelRows(null), [])
  assert.equal(modelRows([{ requests: 1, cost: 1 }])[0].model, 'unknown')
})
test('Thinking column: old-core rows render "—"; estimates carry "est." and their basis', () => {
  const old = modelRows([{ model: 'old', requests: 5, cost: 1 }])[0]
  assert.equal(old.thinking.text, '—'); assert.equal(old.thinkingSpeed, '')
  const e = modelRows([{ model: 'e', thinking_ms_total: 2500, thinking_basis: 'estimated', speed_basis: 'default', speed_samples: 0 }])[0]
  assert.equal(e.thinking.text, 'est. 2.5s'); assert.equal(e.thinking.sr, '2.5 seconds, estimated')
  assert.equal(e.thinkingSpeed, 'default speed')
  const s = modelRows([{ model: 's', thinking_ms_total: 2500, thinking_basis: 'estimated', speed_basis: 'measured_median', speed_samples: 9 }])[0]
  assert.equal(s.thinkingSpeed, 'speed from 9 timed calls')
  const n = modelRows([{ model: 'n', thinking_ms_total: 0, thinking_basis: 'none', speed_basis: 'default' }])[0]
  assert.equal(n.thinking.text, '—'); assert.equal(n.thinkingSpeed, '')
})
test('Thinking column: mixed and measured paths', () => {
  const x = modelRows([{ model: 'x', thinking_ms_total: 4000, thinking_basis: 'mixed', speed_basis: 'default' }])[0]
  assert.equal(x.thinking.text, 'partly est. 4.0s'); assert.equal(x.thinkingSpeed, 'default speed')
  const m = modelRows([{ model: 'm', thinking_ms_total: 4000, thinking_basis: 'measured', speed_basis: 'default' }])[0]
  assert.equal(m.thinking.text, '4.0s'); assert.equal(m.thinking.estimated, false); assert.equal(m.thinkingSpeed, '')
})
