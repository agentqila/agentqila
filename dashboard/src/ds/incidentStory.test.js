import test from 'node:test'
import assert from 'node:assert/strict'
import { incidentTabAction, incidentStory } from './incidentStory.js'
import { pageWhy } from './pageWhy.js'

const RUN = '11111111-1111-4111-8111-111111111111'

test('incident detail: a Why for /incidents/<id>; the story is the flagged run\'s own (no invented measure or baseline)', () => {
  assert.ok(pageWhy('/incidents/INC-7'), 'detail has a why')
  assert.ok(pageWhy('/w/ws1/incidents/INC-7'))
  assert.equal(pageWhy('/incidents/feed'), pageWhy('/incidents/feed'))
  const s = incidentStory({ run: { run_id: RUN, status: 'blocked', total_cost_usd: 0.5, duration_s: 30, parent_run_id: null } }, { rootLabel: '' })
  assert.equal(s.text, 'Flagged run: blocked in 30s, $0.50; 0 sub-agents; this is the root run')
  assert.equal(s.tone, 'bad')
  assert.equal(incidentStory(null), null)
})

test('one action per Incidents tab and on the detail; the detail action opens the flagged run\'s warnings', () => {
  assert.deepEqual(incidentTabAction('detail', { run: RUN }), { action: { label: 'Open the flagged run', to: '' }, allowed: true, perm: '', entity: { kind: 'run', id: RUN, tab: 'warnings' } })
  assert.equal(incidentTabAction('detail', {}).action.to, '/runs')
  for (const t of ['open', 'feed', 'agent']) assert.ok(incidentTabAction(t, {}).action.to, t)
  assert.equal(incidentTabAction('nope', {}), null)
})
