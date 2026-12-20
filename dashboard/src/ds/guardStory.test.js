import test from 'node:test'
import assert from 'node:assert/strict'
import { paramRule, paramTool, paramAlert, guardTabAction, topRuleOf } from './guardStory.js'
import { entityLink } from './entityLinks.js'

const qs = (kind, id) => entityLink({ kind, id }).href.split('?')[1]

test('?rule= ?tool= ?alert= from ds/entityLinks are read back, validated, never guessed', () => {
  assert.equal(paramRule(qs('rule', 'block-secrets.v2')), 'block-secrets.v2')
  assert.equal(paramTool(qs('tool', 'mcp__github__create_issue')), 'mcp__github__create_issue')
  assert.equal(paramAlert(qs('alert', '42')), '42')
  assert.equal(paramRule('rule=a b'), '')
  assert.equal(paramTool('tool=<x>'), '')
  assert.equal(paramAlert(''), '')
})

test('the top rule comes from the analytics answer the hub already reads; none is a dash, not a guess', () => {
  assert.deepEqual(topRuleOf({ top_rules: [{ rule_id: 'r1', name: 'No secrets' }] }), { id: 'r1', name: 'No secrets' })
  assert.equal(topRuleOf({ top_rules: [] }), null)
  assert.equal(topRuleOf('refused'), null)
})

test('one action per Safety tab with its privilege (Appendix A)', () => {
  const g = guardTabAction('guard', { role: 'viewer', rule: { id: 'r1', name: 'No secrets' } })
  assert.equal(g.action.label, 'Edit rule No secrets'); assert.deepEqual(g.entity, { kind: 'rule', id: 'r1' })
  assert.equal(g.allowed, false); assert.equal(g.perm, 'rule write')
  assert.equal(guardTabAction('guard', { role: 'admin' }).action.label, 'Open the rules')
  assert.equal(guardTabAction('alerts', { role: 'viewer' }).allowed, false)
  assert.deepEqual(guardTabAction('tools', { tool: 'Read' }).entity, { kind: 'tool', id: 'Read' })
  for (const t of ['guard', 'security', 'alerts', 'tools', 'attachments', 'approvals']) assert.ok(guardTabAction(t, {}).action.label, t)
  assert.equal(guardTabAction('nope', {}), null)
})

test('approvals: any role with write (not viewer) may act; the server decides the rest', () => {
  assert.equal(guardTabAction('approvals', { role: 'editor' }).allowed, true)
  assert.equal(guardTabAction('approvals', { role: 'admin' }).allowed, true)
  assert.equal(guardTabAction('approvals', { role: null }).allowed, true)
  const v = guardTabAction('approvals', { role: 'viewer' })
  assert.equal(v.allowed, false); assert.equal(v.perm, 'write')
})
