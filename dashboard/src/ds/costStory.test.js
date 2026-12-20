import test from 'node:test'
import assert from 'node:assert/strict'
import { paramModel, paramAgent, costTabAction } from './costStory.js'
import { entityLink } from './entityLinks.js'

test('?model= and ?agent= (the entity links of ds/entityLinks) are read back, validated, never guessed', () => {
  const href = entityLink({ kind: 'model', id: 'claude-opus-4-1@2025' }).href
  assert.equal(paramModel(href.split('?')[1]), 'claude-opus-4-1@2025')
  assert.equal(paramModel(new URLSearchParams('model=us.anthropic.claude-sonnet:0')), 'us.anthropic.claude-sonnet:0')
  assert.equal(paramModel('model=<script>'), '')
  assert.equal(paramModel(''), '')
  assert.equal(paramAgent(entityLink({ kind: 'agent', id: 'planner-1' }).href.split('?')[1]), 'planner-1')
  assert.equal(paramAgent('agent=' + 'x'.repeat(200)), '')
})

test('each Cost tab has one primary action with its privilege (Appendix A)', () => {
  assert.deepEqual(costTabAction('savings', { role: 'admin' }), { action: { label: 'Turn on a strategy', to: '/settings/configuration' }, allowed: true, perm: 'config write' })
  assert.equal(costTabAction('savings', { role: 'viewer' }).allowed, false)
  assert.equal(costTabAction('limits', { role: 'viewer' }).perm, 'budget write')
  assert.deepEqual(costTabAction('agents', { role: 'viewer', agent: 'planner' }).entity, { kind: 'agent', id: 'planner' })
  assert.equal(costTabAction('agents', {}).action.to, '/runs')
  assert.equal(costTabAction('models', {}).action.label, 'Compare two models')
  assert.equal(costTabAction('combined', {}).action.to, '/guard')
  assert.equal(costTabAction('nope', {}), null)
})
