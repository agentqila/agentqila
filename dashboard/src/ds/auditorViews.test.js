import test from 'node:test'
import assert from 'node:assert/strict'
import { AUDIT_TABS, pickAuditTab, configRows, wouldDenyRows, evidenceRows } from './auditorViews.js'

test('audit tabs: Log and Decisions; unknown falls back to Log', () => {
  assert.deepEqual(AUDIT_TABS.map(t => t.id), ['log', 'decisions'])
  assert.equal(pickAuditTab('decisions'), 'decisions')
  assert.equal(pickAuditTab('x'), 'log')
})

test('decisions view models shape the server rows and never invent figures', () => {
  assert.deepEqual(configRows({ rows: [{ id: 1, at: 't', action: 'a_change', resource_id: '', actor: 'x' }] }),
    [{ id: 1, at: 't', action: 'a_change', resource: '—', actor: 'x' }])
  assert.deepEqual(wouldDenyRows({ rows: [{ workspace_id: 'w', application_id: 'a', tool: 'shell', reason: 'r', count: '3', last_seen: null }] })[0].count, 3)
  assert.equal(evidenceRows({ available: false, rows: [] }), null)
  assert.deepEqual(evidenceRows({ available: true, rows: [] }), [])
  assert.deepEqual(configRows(null), [])
})
