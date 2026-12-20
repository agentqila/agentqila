import test from 'node:test'
import assert from 'node:assert/strict'
import { coverageModel, retentionRows, auditCsv } from './complianceView.js'
import { decisionOf } from './auditLog.js'

test('coverage: budget and grants are counted from what was read; unreadable grants are null', () => {
  const nodes = [{ id: 'c', kind: 'catalog' }, { id: 'n1', kind: 'namespace', parent: 'c', name: 'One' }, { id: 'n2', kind: 'namespace', parent: 'c', name: 'Two' }]
  const m = coverageModel({ nodes, summaries: { n1: { budget_usd: 100 }, n2: { budget_usd: null } }, grants: [{ scope: 'n1' }] })
  assert.deepEqual(m.budget, { n: 1, of: 2, missing: ['Two'] })
  assert.deepEqual(m.grants, { n: 1, of: 2 })
  assert.equal(coverageModel({ nodes, summaries: {}, grants: null }).grants, null)
  assert.equal(coverageModel({ nodes: [] }).budget, null)
  assert.deepEqual(coverageModel({ nodes, summaries: {}, grants: [{ scope: 'c' }] }).grants, { n: 2, of: 2 })
})

test('retention rows say Unknown instead of guessing', () => {
  assert.equal(retentionRows(null, null)[0].v, 'Unknown')
  const r = retentionRows({ recording: { store_content: true, content_protection: 'tokenized' }, rows: 1200 }, { mode: 'standard', keySet: true })
  assert.deepEqual(r.map(x => x.v), ['On', '1,200', 'tokenized', 'Set'])
})

test('audit csv quotes cells and neutralises formulas', () => {
  const csv = auditCsv([{ timestamp: 't', actor: 'a,b', action: 'POST /x', resource_id: '', detail: '=cmd status=403' }], decisionOf)
  const [head, row] = csv.split('\n')
  assert.equal(head, 'when,who,what,resource,decision,reason')
  assert.match(row, /"a,b"/); assert.match(row, /Denied/); assert.match(row, /'=cmd/)
})

test('retention: stored rows say Counting… while the background count runs, ~N for the estimate', () => {
  const row = (st) => retentionRows(st, null).find((r) => r.k === 'Stored rows').v
  assert.equal(row({ rows: 0, counts_state: 'computing' }), 'Counting…')
  assert.equal(row({ rows: 1200, counts_state: 'computing', approximate: true }), '~1,200 (counting…)')
  assert.equal(row({ rows: 0, counts_state: 'unavailable' }), 'Unavailable')
  assert.equal(row({ rows: 5, counts_state: 'fresh', counts_at: '2026-11-15T10:00:00Z' }), '5')
  assert.equal(row({ rows: 5 }), '5')
})
