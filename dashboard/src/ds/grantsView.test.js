import test from 'node:test'
import assert from 'node:assert/strict'
import { PLANNED_VERBS, PRIVILEGES, WHO_KINDS, principalKind, kindLabel, onInfo, grantDate, grantRow, formScope, canGrant, GRANTS_RULES } from './grantsView.js'

test('principal kind: the server first, else the id', () => {
  assert.equal(principalKind('alice', 'service_principal'), 'service_principal')
  assert.equal(principalKind('grp_0123456789abcdef'), 'group')
  assert.equal(principalKind('alice'), 'user')
  assert.equal(kindLabel('user'), 'Person')
  assert.equal(kindLabel('service_principal'), 'Service')
})

test('on info for nodes and assets', () => {
  assert.deepEqual(onInfo('ns_a', { kind: 'namespace', name: 'Support' }), { kind: 'Namespace', name: 'Support', detail: '' })
  assert.equal(onInfo('cat_x').kind, 'Catalog')
  assert.deepEqual(onInfo('asset_0123456789abcdef', null, { kind: 'mcp_server', name: 'github' }), { kind: 'Asset', name: 'github', detail: 'MCP server' })
})

test('grant row: kinds, date, and locked connector grants', () => {
  const ctx = { nodes: { ns_a: { kind: 'namespace', name: 'Support' } }, mirrors: { cat_m: { status: 'ok' } } }
  const r = grantRow({ principal: 'grp_0123456789abcdef', scope: 'ns_a', privilege: 'read', granted_by: 'admin', granted_at: '2026-10-31T10:00:00+00:00' }, ctx)
  assert.equal(r.whoLabel, 'Group')
  assert.equal(r.onKind, 'Namespace')
  assert.equal(r.when, '2026-10-31')
  assert.equal(r.locked, false)
  assert.equal(grantRow({ principal: 'bob', scope: 'cat_m', privilege: 'read', granted_by: 'x' }, ctx).locked, true)
  const c = grantRow({ principal: 'bob', scope: 'ns_a', privilege: 'read', granted_by: 'connector:abc' }, ctx)
  assert.equal(c.locked, true)
  assert.match(c.lockedText, /^Managed by/)
  assert.equal(grantDate(undefined), '')
})

test('add form: ladder is browse..manage, only person and group can be granted', () => {
  assert.deepEqual(PRIVILEGES, ['browse', 'read', 'content', 'manage'])
  assert.deepEqual(WHO_KINDS.filter(w => w.enabled).map(w => w.id), ['user', 'group'])
  assert.ok(WHO_KINDS.filter(w => !w.enabled).every(w => w.reason))
  assert.equal(formScope({ onKind: 'asset', asset: 'asset_1', node: 'ns_1' }), 'asset_1')
  assert.equal(canGrant({ principal: 'a', onKind: 'node', node: 'ns_1', privilege: 'read' }), true)
  assert.equal(canGrant({ principal: 'a', onKind: 'asset', asset: '', node: 'ns_1', privilege: 'read' }), false)
  assert.match(GRANTS_RULES, /never do more than the person/)
})

test('planned verbs are listed but never grantable', () => {
  assert.deepEqual(PLANNED_VERBS.map(v => v.id), ['use', 'invoke', 'delegate'])
  assert.ok(PLANNED_VERBS.every(v => !PRIVILEGES.includes(v.id) && /Planned/.test(v.reason)))
  assert.equal(canGrant({ principal: 'a', onKind: 'node', node: 'ns_1', privilege: 'use' }), false)
})
