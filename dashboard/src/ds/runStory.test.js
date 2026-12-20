import test from 'node:test'
import assert from 'node:assert/strict'
import { runStory, RUN_TAB_WHY, runAction } from './runStory.js'
import { RUN_TABS } from '../runsShared.js'
import { pageWhy } from './pageWhy.js'

const RUN = '11111111-1111-4111-8111-111111111111'
const data = { run: { run_id: RUN, total_cost_usd: 1.234, duration_s: 95, total_tool_calls: 12, status: 'completed' }, children: [{ run_id: 'c1' }, { run_id: 'c2' }] }

test('run headline: cost, duration, sub-agents and tool calls from the run detail, with the root named', () => {
  const s = runStory('overview', { ...data, run: { ...data.run, parent_run_id: 'p1' } }, { rootLabel: 'abcd1234' })
  assert.equal(s.text, 'Completed in 1m 35s, $1.23; 2 sub-agents, 12 tool calls; root: abcd1234')
  assert.equal(s.basis, 'measured')
  // a root run says so instead of naming itself
  assert.match(runStory('overview', data).text, /this is the root run$/)
  // nothing recorded yet: no story (the PageStory no-data reason shows instead), never "$0.00"
  assert.equal(runStory('overview', { run: {} }), null)
  assert.equal(runStory('overview', null), null)
})

test('every run tab has a Why sentence; the run page route has a PAGE_WHY entry', () => {
  for (const t of RUN_TABS) assert.ok(RUN_TAB_WHY[t.id] && RUN_TAB_WHY[t.id].length > 10, t.id)
  assert.ok(pageWhy(`/runs/${RUN}`), 'run page has a why')
  assert.ok(pageWhy(`/w/ws1/runs/${RUN}`), 'also in a workspace')
  assert.equal(pageWhy('/runs/not-a-run'), null)
})

test('the primary action: Replay needs write; disabled with the reason for a viewer', () => {
  assert.deepEqual(runAction(RUN, { canWrite: true }), { action: { label: 'Replay with another model', to: `/runs/${RUN}/replay` }, allowed: true, perm: 'write' })
  assert.equal(runAction(RUN, { canWrite: false }).allowed, false)
})
