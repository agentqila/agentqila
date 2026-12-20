import test from 'node:test'
import assert from 'node:assert/strict'
import { savingsStory, modelsStory, combinedStory, checksStory, abTestsStory } from './tabStories.js'

test('savings: tokens removed, share of input, the dollar estimate; nothing saved still offers the action', () => {
  const s = savingsStory({ tokens_saved: 998778, pct_of_input: 0.7, usd_saved: 0.336343 })
  assert.match(s.text, /999K tokens were removed before the model saw them \(0\.7% of the input\), about \$0\.34 saved\./)
  assert.equal(s.basis, 'estimated')
  assert.equal(s.action.to, '/settings/configuration')
  const z = savingsStory({ tokens_saved: 0 })
  assert.match(z.text, /removed nothing/)
  assert.equal(z.action.label, 'Turn on a strategy')
  assert.equal(savingsStory(null), null)
})

test('models: count, calls, cost, biggest spender and the least reliable model', () => {
  const d = { range: '24h', models: [
    { model: 'claude-sonnet-5-5', calls: 411, cost: 14.99, spend_share: 0.76, failed_calls: 1, failure_rate: 0.0024 },
    { model: 'claude-haiku-5-5', calls: 100, cost: 2.5, spend_share: 0.24, failed_calls: 5, failure_rate: 0.05 },
  ] }
  const s = modelsStory(d)
  assert.match(s.text, /2 models answered 511 calls in the last 24h, costing \$17\.49\./)
  assert.match(s.text, /claude-sonnet-5-5 takes 76% of the spend\./)
  assert.match(s.text, /Least reliable: claude-haiku-5-5, 5 of 100 calls failed\./)
  assert.equal(s.basis, 'measured')
  assert.equal(modelsStory({ range: '7d', models: [{ model: 'm', calls: 1, cost: 1, cost_approximate: true }] }).basis, 'estimated')
  assert.match(modelsStory({ range: '24h', models: [] }).text, /No model answered a call in the last 24h/)
  assert.equal(modelsStory(null), null)
})

test('combined: spend with what guard stopped; no spend figure draws nothing', () => {
  const s = combinedStory({ llm_cost: 915.8365 }, { blocks: 12, total_pii: 2457, total_secrets: 65 })
  assert.match(s.text, /^\$915\.84 of model spend in the last 30 days\. Guard blocked 12 actions; 2,457 personal-data findings and 65 secrets\.$/)
  assert.equal(s.action.to, '/guard')
  assert.match(combinedStory({ llm_cost: 1 }, null).text, /^\$1\.00 of model spend in the last 30 days\.$/)
  assert.equal(combinedStory({}, {}), null)
})

test('checks: calls scored and a heuristic score labelled as an estimate', () => {
  const s = checksStory({ total_calls: 52931, avg_quality: 1, total_blocked: 12, total_pii: 2456 })
  assert.match(s.text, /52,931 calls were scored; the average heuristic quality score is 1\.00 \(an estimate, not a measure of accuracy\)\./)
  assert.match(s.text, /12 were blocked and 2,456 personal-data findings were found\./)
  assert.equal(s.basis, 'estimated')
  assert.equal(s.action.to, '/offline-eval/runs')
  assert.match(checksStory({ total_calls: 0 }).text, /No call has been scored yet/)
  assert.equal(checksStory(null), null)
})

test('ab tests: none recorded, or how many', () => {
  assert.match(abTestsStory([]).text, /No A\/B test has been recorded/)
  assert.match(abTestsStory([{}, {}]).text, /2 A\/B tests are recorded/)
  assert.equal(abTestsStory(undefined), null)
})
