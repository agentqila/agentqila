import test from 'node:test'
import assert from 'node:assert/strict'
import { searchRequest, applyStatus, resultRow, runStatus, searchNote, isFullId, statusWord, SEARCH_LIMIT, STATUS_SCAN_LIMIT } from './runSearch.js'
import { topologyUrl, runScope, runsScope, overallScope } from './scope.js'

const A = '0f5e2a7c-1111-4222-8333-444455556666'
const B = '1a2b3c4d-1111-4222-8333-444455556666'

test('searchRequest: text goes to the server as q, newest first, capped; no text lists the newest runs', () => {
  const r = searchRequest('  opus build ', '7d', Date.parse('2026-11-03T00:00:00Z'))
  assert.equal(r.mode, 'server'); assert.equal(r.params.get('q'), 'opus build'); assert.equal(r.params.get('limit'), String(SEARCH_LIMIT))
  assert.equal(r.params.get('sort'), 'recent'); assert.equal(r.params.get('since'), '2026-10-27T00:00:00.000Z')
  assert.equal(searchRequest('', '24h').mode, 'recent'); assert.equal(searchRequest('', '24h').params.has('q'), false)
  assert.equal(searchRequest('x'.repeat(200)).params.get('q').length, 64)
})

test('searchRequest: a status word is matched here over a larger scan, not sent as text', () => {
  const r = searchRequest('Active')
  assert.equal(r.mode, 'status'); assert.equal(r.status, 'active'); assert.equal(r.params.has('q'), false); assert.equal(r.limit, STATUS_SCAN_LIMIT)
  assert.equal(statusWord('title'), '')
})

test('applyStatus and runStatus use recorded fields only', () => {
  const runs = [{ run_id: A, active: { expires_in_s: 5 }, ended_at: 'x' }, { run_id: B, ended_at: '2026-11-01T00:00:00Z', errors: 2 }, { run_id: 'c' }]
  assert.deepEqual(applyStatus(runs, 'active').map(r => r.run_id), [A])
  assert.deepEqual(applyStatus(runs, 'ended').map(r => r.run_id), [B])
  assert.deepEqual(applyStatus(runs, 'errors').map(r => r.run_id), [B])
  assert.equal(applyStatus(runs, '').length, 3)
  assert.equal(runStatus(runs[2]), null) // nothing recorded -> no status, never a guess
})

test('resultRow: short id, title, client, cost and subagent count, null when not recorded', () => {
  const row = resultRow({ run_id: A, title: 'Fix build', client: 'claude_code', model: 'opus', started_at: 't', ended_at: 't', total_cost_usd: 1.5, subagents: 3 })
  assert.deepEqual([row.short, row.title, row.client, row.cost, row.subagents, row.status], ['0f5e2a7c', 'Fix build', 'claude_code', 1.5, 3, 'ended'])
  const bare = resultRow({ run_id: B })
  assert.equal(bare.cost, null); assert.equal(bare.subagents, null); assert.equal(bare.status, null)
})

test('searchNote never hides a cut: it says newest N when the limit is hit', () => {
  const r = searchRequest('abc')
  assert.match(searchNote(r, SEARCH_LIMIT, '7 days'), /newest 50 matches/)
  assert.match(searchNote(r, 2, '7 days'), /^2 matching runs/)
  assert.match(searchNote(searchRequest('ended'), 10, '7 days'), /Searching the newest 200 runs/)
  assert.equal(isFullId(A), true); assert.equal(isFullId('0f5e'), false)
})

test('topologyUrl: runs land on the graph, Overall is explicit, a bare /topology is the search', () => {
  assert.equal(topologyUrl(runScope(A)), `/runs/topology?run=${A}`)
  assert.equal(topologyUrl(runsScope([A, B])), `/runs/topology?runs=${A}%2C${B}`)
  assert.equal(topologyUrl(overallScope('24h')), '/runs/topology?range=24h&overall=1')
})
