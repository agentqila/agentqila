import test from 'node:test'
import assert from 'node:assert/strict'
import { applicationRows, pendingProposals, agentRows, agentsNote, isWorkspaceAdmin, fmtSpend, fmtWhen } from './applicationsView.js'
import { tableView } from './table.js'

const apps = [
  { application_id: 'a1', name: 'Support', environment: 'production', status: 'active', agents: { writer: {}, triage: {} }, usage: { runs: 12, last_used: '2026-11-19T10:00:00+00:00', cost_usd: 1.5, requests: 40 } },
  { application_id: 'a2', name: 'Batch', environment: 'staging', status: 'disabled', agents: {} },
  { application_id: 'a3', name: 'Search', environment: 'production', status: 'active', agents: { x: {} }, usage: { runs: 3, last_used: '2026-11-18T10:00:00+00:00', cost_usd: 0.004, requests: 5 } },
]

test('rows are flat with usage and the agents count; no usage reads as zero', () => {
  const rows = applicationRows(apps)
  assert.deepEqual([rows[0].runs, rows[0].agents_count, rows[0].cost_usd, rows[0].requests], [12, 2, 1.5, 40])
  assert.deepEqual([rows[1].runs, rows[1].last_used, rows[1].agents_count], [0, '', 0])
  assert.deepEqual(applicationRows(undefined), [])
})

test('the list sorts by runs, spend and last used through the table core', () => {
  const rows = applicationRows(apps)
  const names = sort => tableView(rows, { sort }).rows.map(r => r.name)
  assert.deepEqual(names({ key: 'runs', dir: 'desc' }), ['Support', 'Search', 'Batch'])
  assert.deepEqual(names({ key: 'cost_usd', dir: 'asc' }), ['Batch', 'Search', 'Support'])
  assert.equal(names({ key: 'last_used', dir: 'desc' })[0], 'Support')
})

test('only pending proposals are listed', () => {
  const list = [{ name: 'a', state: 'pending' }, { name: 'b', state: 'approved' }, { name: 'c', state: 'dismissed' }]
  assert.deepEqual(pendingProposals(list).map(p => p.name), ['a'])
  assert.deepEqual(pendingProposals(null), [])
})

test('agents: registered or discovered, with a note', () => {
  const data = { runs_read: 9, agents: [{ agent: 'w', registered: true, runs: 4, requests: 8, cost_usd: 0.2 }, { agent: 'z', registered: false, runs: 2, requests: 3, cost_usd: 0 }] }
  assert.deepEqual(agentRows(data).map(r => r.state), ['registered', 'discovered'])
  assert.match(agentsNote(data), /1 discovered agent is not registered yet.*9 most recent/)
  assert.match(agentsNote({ agents: [] }), /No agent has run/)
  assert.match(agentsNote({ agents: [{ agent: 'w', registered: true }] }), /Every agent seen is registered/)
})

test('workspace admin: installation admin or ws_role admin of this workspace', () => {
  const ws = [{ id: 'w1', ws_role: 'admin' }, { id: 'w2', ws_role: 'viewer' }]
  assert.equal(isWorkspaceAdmin({ role: 'admin' }, null, 'w2'), true)
  assert.equal(isWorkspaceAdmin({ role: 'operator' }, ws, 'w1'), true)
  assert.equal(isWorkspaceAdmin({ role: 'operator' }, ws, 'w2'), false)
  assert.equal(isWorkspaceAdmin(null, null, 'w1'), false)
})

test('formatting', () => {
  assert.equal(fmtSpend(0), '$0.00'); assert.equal(fmtSpend(0.004), '<$0.01'); assert.equal(fmtSpend(1.5), '$1.50')
  assert.equal(fmtWhen(null), 'never'); assert.match(fmtWhen('2026-11-19T10:00:00+00:00'), /^Nov 19, 2026, \d{1,2}:\d{2} (AM|PM) \S+$/, 'the viewer zone is named')
})

test('environment and agent choices: usual values first, existing ones kept, invalid ids dropped', async () => {
  const { ENVIRONMENTS, environmentChoices, environmentProblem, agentChoices } = await import('./applicationsView.js')
  assert.deepEqual(environmentChoices([]), ENVIRONMENTS)
  assert.deepEqual(environmentChoices([{ environment: 'qa' }, { environment: 'production' }, { environment: 'dr' }]), [...ENVIRONMENTS, 'dr', 'qa'])
  assert.equal(environmentProblem('prod-eu'), ''); assert.match(environmentProblem('has space'), /letters/); assert.match(environmentProblem('x'.repeat(49)), /48/)
  assert.deepEqual(agentChoices({ agents: [{ name: 'b' }, { name: 'a' }] }, { agents: [{ agent: 'c' }, { agent: 'a' }] }, { d: {}, 'bad id': {} }), ['a', 'b', 'c', 'd'])
  assert.deepEqual(agentChoices(null, null, []), [])
})

test('evaluation limits: read, write, clear, reject out of range', async () => {
  const { readLimits, writeLimit } = await import('./applicationsView.js')
  assert.deepEqual(readLimits('{}'), { sample_rate: '', budget_usd: '' })
  assert.deepEqual(readLimits('{"evaluation":{"sample_rate":0.1,"budget_usd":5}}'), { sample_rate: '0.1', budget_usd: '5' })
  assert.equal(readLimits('nope'), null); assert.equal(readLimits('[]'), null)
  const j = writeLimit('{"evaluation":{"enabled":true}}', 'sample_rate', '0.25')
  assert.deepEqual(JSON.parse(j), { evaluation: { enabled: true, sample_rate: 0.25 } })
  assert.deepEqual(JSON.parse(writeLimit(j, 'sample_rate', '')), { evaluation: { enabled: true } })
  assert.equal(writeLimit('{}', 'sample_rate', '1.5'), null); assert.equal(writeLimit('{}', 'budget_usd', '-1'), null)
  assert.equal(writeLimit('{}', 'budget_usd', 'abc'), null); assert.equal(writeLimit('{', 'budget_usd', '1'), null)
  assert.equal(JSON.parse(writeLimit('{"x":1}', 'budget_usd', '5')).x, 1, 'other keys are kept')
})

test('response bodies: non-JSON and empty answers do not throw; failures read as the server error or the status', async () => {
  const { readBody, failureMessage } = await import('./applicationsView.js')
  const resp = (text) => ({ text: async () => text })
  assert.deepEqual((await readBody(resp('{"a":1}'))).data, { a: 1 })
  assert.equal((await readBody(resp('<html>502</html>'))).data, null)
  assert.equal((await readBody(resp(''))).data, null)
  assert.equal(failureMessage(502, null), 'HTTP 502'); assert.equal(failureMessage(409, { error: 'version_conflict' }), 'version_conflict')
})
