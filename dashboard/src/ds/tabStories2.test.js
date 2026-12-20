import test from 'node:test'
import assert from 'node:assert/strict'
import { limitsStory, agentsStory, reliabilityStory, datasetsStory } from './tabStories.js'

test('limits: tokens, biggest source, and an honest "no limit" with the action to set one', () => {
  const s = limitsStory({ window: '24h', total_tokens: 14506116, by_source: [{ source_type: 'tool', tokens: 6246842, pct: 43.1 }], limits: {}, alerts: [] })
  assert.match(s.text, /14\.5M tokens were sent in the last 24h; tool is the biggest source \(43\.1%\)\./)
  assert.match(s.text, /No token limit is set/)
  assert.deepEqual(s.action, { label: 'Set a limit', to: '/admin/budgets' })
  const l = limitsStory({ window: '24h', total_tokens: 5, by_source: [], limits: { a: {} }, alerts: [{}, {}] })
  assert.match(l.text, /1 agent limit is set, 2 alerts raised/)
  assert.equal(l.action.label, 'Review the limits')
  assert.equal(limitsStory(null), null)
})

test('agents: spend, agents, runs, cache saving; empty window; approximate cost is labelled', () => {
  const s = agentsStory({ llm_cost: 915.8365, unique_agents: 3, runs: 1320, cache_savings: 8062.3, cache_savings_pct: 89.8, llm_cost_approximate: false }, 168)
  assert.match(s.text, /\$915\.84 of model spend across 3 agents in the last 7 days\./)
  assert.match(s.text, /1,320 runs in all/)
  assert.match(s.text, /prompt cache saved about \$8,062\.30 \(89\.8%\)/)
  assert.equal(s.basis, 'measured')
  assert.equal(agentsStory({ llm_cost: 1, runs: 1, llm_cost_approximate: true }, 24).basis, 'estimated')
  assert.match(agentsStory({ runs: 0 }, 24).text, /No agent run was recorded/)
})

test('reliability: success rate, failure kinds, provider time, and the runs behind the errors', () => {
  const s = reliabilityStory({ requests: 14868, failed: 44, stream_failed: 21, unreachable: 13, rate_limited: 7, server_errors: 0, client_errors: 3, ok_pct: 99.7, timing: { upstream_p50_ms: 2352.3, upstream_p95_ms: 7965.6, approximate: true } })
  assert.match(s.text, /14,868 requests; 99\.7% succeeded\./)
  assert.match(s.text, /44 failed \(21 stream failures, 13 unreachable, 7 rate limited, 3 client errors\)/)
  assert.match(s.text, /median 2\.4 s, 95th percentile 8\.0 s/)
  assert.equal(s.basis, 'estimated')
  assert.equal(s.action.to, '/runs')
  assert.equal(reliabilityStory({ requests: 10, failed: 0, ok_pct: 100 }).action, null)
  assert.match(reliabilityStory({ requests: 0 }).text, /No request went to a model/)
})

test('datasets: none yet, or how many', () => {
  assert.match(datasetsStory([]).text, /No dataset exists yet/)
  assert.match(datasetsStory([{ id: 1 }, { id: 2 }]).text, /2 datasets are available/)
  assert.equal(datasetsStory(null), null)
})
