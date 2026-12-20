import test from 'node:test'
import assert from 'node:assert/strict'
import { storyModel, storyFor, whyDoModel, findingsStripModel, NO_DATA_DEFAULT } from './pageStory.js'

test('story: loading, honest no-data (never a zero), error, and a story from data', () => {
  assert.deepEqual(storyModel({ loading: true }), { state: 'loading', text: 'Loading...', tone: 'plain', basis: '', vs: '' })
  const nd = storyModel({ data: null, noData: 'No runs recorded in this workspace in 24 h' })
  assert.equal(nd.state, 'nodata'); assert.equal(nd.text, 'No runs recorded in this workspace in 24 h')
  assert.equal(storyModel({}).text, NO_DATA_DEFAULT)
  assert.equal(storyModel({ error: 'HTTP 500' }).state, 'error')
  const s = storyModel({ data: { n: 3 }, story: (d) => ({ text: `${d.n} runs`, tone: 'warn', basis: 'measured', vs: 'yesterday' }) })
  assert.deepEqual(s, { state: 'story', text: '3 runs', tone: 'warn', basis: 'measured', vs: 'yesterday' })
  // a story function that cannot say anything falls back to the no-data reason
  assert.equal(storyModel({ data: {}, story: () => null, noData: 'none' }).state, 'nodata')
  assert.equal(storyModel({ data: {}, story: () => ({ text: 'x', basis: 'guessed' }) }).basis, '')
})

test('storyFor finds a page story by path, ignoring a workspace prefix and query', () => {
  const stories = { '/runs': (d) => ({ text: `${d.failed} failed` }) }
  assert.equal(storyFor('/w/ws1/runs?x=1', { failed: 2 }, stories).text, '2 failed')
  assert.equal(storyFor('/nope', {}, stories), null)
})

test('why/do: the PAGE_WHY sentence plus one action; disabled with the privilege; healthy says no action needed', () => {
  const ok = whyDoModel({ path: '/connect/sources', action: { label: 'Run the check', to: '/connect/sources' } })
  assert.ok(ok.why.length > 10); assert.equal(ok.kind, 'action')
  const denied = whyDoModel({ path: '/connect/sources', action: { label: 'Approve' }, allowed: false, perm: 'approver' })
  assert.equal(denied.kind, 'denied'); assert.equal(denied.reason, 'Needs approver privilege')
  // perm alone (allowed) does not disable the action
  assert.equal(whyDoModel({ path: '/', action: { label: 'Go', to: '/' }, perm: 'read' }).kind, 'action')
  assert.equal(whyDoModel({ path: '/connect/sources', action: { label: 'x' }, healthy: true }).label, 'No action needed')
  assert.equal(whyDoModel({ path: '/no-such-page' }).why, '')
})

test('findings strip: top 3 by severity, and never a silent "0 findings" without a coverage line', () => {
  const f = (key, severity) => ({ key, severity, title: key, evidence: [] })
  const m = findingsStripModel({ findings: [f('a', 'low'), f('b', 'high'), f('c', 'medium'), f('d', 'high')] })
  assert.deepEqual(m.items.map((x) => x.key), ['b', 'd', 'c']); assert.equal(m.more, 1)
  const empty = findingsStripModel({ findings: [] })
  assert.match(empty.coverage, /not wired/)
  assert.equal(findingsStripModel({ findings: [], coverage: { state: 'insufficient_data', reason: 'under 20 requests' } }).coverage, 'Not enough data: under 20 requests')
  assert.equal(findingsStripModel({ findings: [], coverage: { state: 'ok', detectors: 3 } }).coverage, 'No open findings; 3 detectors ran')
  assert.equal(findingsStripModel({ loading: true }).state, 'loading')
})
