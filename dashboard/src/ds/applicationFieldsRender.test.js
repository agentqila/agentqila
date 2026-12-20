// Application form fields: Environment and Agent ID are dropdowns (with an "Other" for a custom id), evaluation limits are
// number inputs over the settings JSON.
import test from 'node:test'
import assert from 'node:assert/strict'
import { renderEntry, P, text } from './ssrHarness.js'

test('render: environment and agent id dropdowns, evaluation limit inputs', async () => {
  const h = await renderEntry(`import React from 'react'
import { renderToString } from 'react-dom/server'
import { EnvironmentField, AgentIdField, EvaluationLimits } from ${P('components', 'ds', 'ApplicationFields.jsx')}
const noop = () => {}
console.log('@@' + JSON.stringify({
  env: renderToString(<EnvironmentField value="production" onChange={noop} apps={[{ environment: 'qa' }]} />),
  envCustom: renderToString(<EnvironmentField value="dr-eu" onChange={noop} apps={[]} />),
  envBad: renderToString(<EnvironmentField value="has space" onChange={noop} apps={[]} />),
  agent: renderToString(<AgentIdField value="" onChange={noop} registry={{ agents: [{ name: 'writer' }] }} appAgents={{ agents: [{ agent: 'critic' }] }} configured={{ planner: {} }} />),
  limits: renderToString(<EvaluationLimits label="App" value={'{"evaluation":{"sample_rate":0.1}}'} onChange={noop} />),
  limitsBadJson: renderToString(<EvaluationLimits label="App" value="{" onChange={noop} />),
}))`)
  const opts = (html) => [...html.matchAll(/<option[^>]*value="([^"]*)"/g)].map((m) => m[1])
  assert.deepEqual(opts(h.env), ['development', 'staging', 'production', 'qa', '__other__'], 'a required field with a value has no empty option')
  assert.ok(!h.env.includes('<input'), 'no free text for a usual value')
  assert.ok(h.envCustom.includes('<input') && h.envCustom.includes('value="dr-eu"') && /<select[^>]*>.*<option value="__other__" selected/.test(h.envCustom), 'a custom value shows Other with its text box')
  assert.ok(text(h.envBad).includes('Use letters, digits'))
  assert.deepEqual(opts(h.agent), ['', 'critic', 'planner', 'writer', '__other__'])
  assert.ok(h.limits.includes('value="0.1"') && text(h.limits).includes('Sampling rate') && text(h.limits).includes('Evaluation budget (USD)'))
  assert.equal(h.limitsBadJson, '')
})
