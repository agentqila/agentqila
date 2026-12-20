import { test } from 'node:test'
import assert from 'node:assert/strict'
import { llmKinds, totalInput, hasKinds, fmtKindsLine, kindRows, fmtContent, contentOf, compressionUsd, fmtCompressionUsd, agentsByCost, contextGauge } from './tokenKinds.js'

const U = { input_tokens: 100, cache_read_tokens: 1000, cache_write_tokens: 1000, cache_write_1h_tokens: 400, output_tokens: 10 }

test('total input counts cache writes once (the 1h part is inside cache_write) and never output', () => {
  // TraceFlowGraph used to add cache_write_1h_tokens on top: 2500 instead of 2100.
  assert.equal(totalInput(U), 2100)
  assert.equal(totalInput({}), 0)
  assert.equal(totalInput({ input_tokens: -5, cache_read_tokens: 'x', cache_write_tokens: 3 }), 3)
  assert.equal(totalInput({ llm_input_tokens: 1, llm_cache_read_tokens: 2, llm_cache_write_tokens: 3, llm_output_tokens: 99 }, 'llm_'), 6)
})

test('llmKinds splits cache writes into 5m and 1h and caps the 1h part', () => {
  assert.deepEqual(llmKinds(U), { input: 100, cacheRead: 1000, cacheWrite: 1000, cacheWrite1h: 400, cacheWrite5m: 600, output: 10, totalInput: 2100 })
  assert.equal(llmKinds({ cache_write_tokens: 5, cache_write_1h_tokens: 9 }).cacheWrite1h, 5)
  assert.equal(hasKinds({ llm_input_tokens: 0 }, 'llm_'), true)
  assert.equal(hasKinds({ llm_input_tokens: null }, 'llm_'), false)
})

test('the kinds line names every kind and the labelled total', () => {
  assert.equal(fmtKindsLine(U), 'uncached in 100 · cache read 1.0k · cache write 1.0k (5m 600 / 1h 400) · out 10 · total in 2.1k')
  assert.equal(fmtKindsLine({ input_tokens: 5, output_tokens: 1 }), 'uncached in 5 · cache read 0 · cache write 0 · out 1 · total in 5')
})

test('kindRows carries each kind with its own cost', () => {
  const rows = kindRows({ llm_input_tokens: 10, llm_cache_read_tokens: 20, llm_cache_write_tokens: 30, llm_cache_write_1h_tokens: 0,
    llm_output_tokens: 40, llm_cost_input: 0.1, llm_cost_cache_read: 0.2, llm_cost_cache_write: 0.3, llm_cost_output: 0.4 }, 'llm_')
  assert.deepEqual(rows.map((r) => [r.key, r.tokens, r.usd]), [['input', 10, 0.1], ['cache_read', 20, 0.2], ['cache_write', 30, 0.3], ['output', 40, 0.4]])
  assert.equal(kindRows(U)[0].usd, null)
  assert.equal(kindRows(U)[2].label, 'Cache write (5m 600 / 1h 400)')
})

test('content sizes are their own figures, with the old field names as fallback', () => {
  assert.equal(fmtContent(12345, 2000), '12.3k → 2.0k')
  assert.deepEqual(contentOf({ content_before_cc_tokens: 1000, content_after_cc_tokens: 250 }), { before: 1000, after: 250, saved: 750, pct: 75 })
  assert.deepEqual(contentOf({ input_tokens: 10, output_tokens: 20 }), { before: 10, after: 20, saved: 0, pct: 0 })
  assert.deepEqual(contentOf(null), { before: 0, after: 0, saved: 0, pct: 0 })
})

test('one compression $ estimate, or none', () => {
  assert.equal(compressionUsd({ compression_usd_saved: 0.25 }), 0.25)
  assert.equal(compressionUsd({ compression_usd_saved: null }), null)
  assert.equal(fmtCompressionUsd({ compression_usd_saved: 1.5 }), '≈ $1.50')
  assert.equal(fmtCompressionUsd({}), '—')
})

test('agents rank by real LLM cost, not by summed tokens', () => {
  const runs = [
    { agent_id: 'big-cheap', llm_cost: 0.5, llm_input_tokens: 0, llm_cache_read_tokens: 9_000_000, llm_cache_write_tokens: 0, llm_output_tokens: 100 },
    { agent_id: 'small-dear', llm_cost: 3, llm_input_tokens: 400_000, llm_cache_read_tokens: 0, llm_cache_write_tokens: 0, llm_output_tokens: 50_000 },
    { agent_id: 'small-dear', llm_cost: 1, llm_input_tokens: 100, llm_output_tokens: 1 },
    { agent_id: 'sdk', llm_cost: null, llm_input_tokens: null, input_tokens: 99_999_999 },
  ]
  const top = agentsByCost(runs)
  assert.deepEqual(top.map((a) => [a.agent, a.cost, a.runs]), [['small-dear', 4, 2], ['big-cheap', 0.5, 1], ['sdk', 0, 1]])
  assert.deepEqual([top[0].totalInput, top[0].output], [400_100, 50_001])
  assert.equal(top[2].totalInput, 0)  // AQ content sizes never count as LLM tokens
  assert.equal(agentsByCost(runs, 1).length, 1)
})

test('context gauge: real window gives a capped bar, unknown window shows the number only', () => {
  assert.deepEqual(contextGauge({ tokens: 160000, window: 200000, pct: 80 }), { tokens: 160000, window: 200000, pct: 80, bar: 80, over: false, label: '160.0k / 200.0k' })
  const over = contextGauge({ tokens: 300000, window: 200000, pct: 150 })
  assert.equal(over.bar, 100)
  assert.equal(over.over, true)
  const unknown = contextGauge({ tokens: 5000, window: null, pct: null })
  assert.equal(unknown.pct, null)
  assert.equal(unknown.label, '5.0k (window unknown)')
  assert.equal(contextGauge(null), null)
  assert.equal(contextGauge({ tokens: 1000, window: 200000 }).pct, 0.5)
})
