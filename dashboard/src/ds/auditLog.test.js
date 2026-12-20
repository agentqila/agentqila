import test from 'node:test'
import assert from 'node:assert/strict'
import { isChange, changeType, decisionOf, beforeAfter, summary, changeRows, decisionCounts } from './auditLog.js'

const row = extra => ({ id: 1, timestamp: '2026-01-01T00:00:00', actor: 'ann', resource_id: '', detail: '', action: '', ...extra })

test('writes are changes; reads and sign-ins are not', () => {
  assert.equal(isChange({ action: 'PUT /api/admin/catalog/grants' }), true)
  assert.equal(isChange({ action: 'budget.set' }), true)
  assert.equal(isChange({ action: 'GET /api/audit' }), false)
  assert.equal(isChange({ action: 'login' }), false)
})

test('change types come from the route or named action', () => {
  assert.equal(changeType({ action: 'POST /api/rules' }), 'rule')
  assert.equal(changeType({ action: 'PUT /api/guard/settings/{scope}' }), 'rule')
  assert.equal(changeType({ action: 'DELETE /api/admin/catalog/grants' }), 'grant')
  assert.equal(changeType({ action: 'PUT /api/account/tool-policy' }), 'policy')
  assert.equal(changeType({ action: 'quota.set' }), 'budget')
  assert.equal(changeType({ action: 'PUT /api/admin/catalog/namespaces/{namespace_id}/budget' }), 'budget')
  assert.equal(changeType({ action: 'user_create' }), 'access')
  assert.equal(changeType({ action: 'POST /api/other' }), 'other')
})

test('decision and before/after only from what the row records', () => {
  assert.deepEqual(decisionOf({ detail: 'status=403' }), { code: 403, label: 'Denied' })
  assert.equal(decisionOf({ detail: 'status=204' }).label, 'Applied')
  assert.equal(decisionOf({ detail: 'status=500' }).label, 'Failed')
  assert.equal(decisionOf({ detail: 'role=admin' }), null)
  assert.deepEqual(beforeAfter({ detail: '{"old":{"a":1},"new":{"a":2}}' }), { old: { a: 1 }, new: { a: 2 } })
  assert.equal(beforeAfter({ detail: 'status=200' }), null)
  assert.match(summary({ action: 'budget.set', resource_id: 'w1', detail: '{"old":null,"new":{"usd":5}}' }), /none -> \{"usd":5\}/)
})

test('changeRows filters by type and sorts newest first', () => {
  const rows = [
    row({ action: 'POST /api/rules', timestamp: '2026-01-01', detail: 'status=200' }),
    row({ action: 'PUT /api/admin/catalog/grants', timestamp: '2026-02-01', detail: 'status=403', actor: 'bob' }),
    row({ action: 'GET /api/audit', timestamp: '2026-03-01' }),
  ]
  assert.equal(changeRows(rows).length, 2)
  assert.equal(changeRows(rows)[0].type, 'grant')
  assert.equal(changeRows(rows, 'rule').length, 1)
  assert.deepEqual(decisionCounts(rows), { applied: 1, denied: 1, failed: 0, other: 1 })
})
