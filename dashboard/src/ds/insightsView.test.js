import test from 'node:test'
import assert from 'node:assert/strict'
import { modelRows, setupSteps, doneCount, reportSections } from './insightsView.js'

test('insights: model rows carry cost per request only when both numbers exist', () => {
  const rows = modelRows({ models: [{ model: 'claude-sonnet-5-5', requests: 10, cost: 5 }, { model: 'x', requests: 0, cost: 1 }, { requests: 3 }] })
  assert.equal(rows.length, 2)
  assert.equal(rows[0].model, 'sonnet-5-5'); assert.equal(rows[0].costPerRequest, 0.5)
  assert.equal(rows[1].costPerRequest, null)
  assert.deepEqual(modelRows(undefined), [])
})

test('insights: setup steps say unknown when the console cannot tell, and count only real done steps', () => {
  const s = setupSteps({ proxy: { reachable: true }, runs: { runs: [{}] }, channels: { channels: [] }, storage: { recording: { store_content: false } } })
  assert.equal(s.length, 6)
  assert.deepEqual(s.map(x => x.state), ['done', 'unknown', 'unknown', 'done', 'todo', 'check'])
  assert.equal(doneCount(s), 2)
  assert.ok(setupSteps().every(x => x.state === 'unknown'))
})

test('insights: weekly report never states a number it was not given', () => {
  const none = reportSections({})
  assert.ok(none.slice(0, 4).every(r => r.text === null))
  assert.equal(none[4].capture, 'comp2.approvals')
  const some = reportSections({ usage: { totals: { cost: 12.5 } }, overview: { compression: { tokens_saved: 2000, usd_saved: 1.5, pct_of_input: 31.04 } }, evaluation: { avg_score: 0.82, scored: 40 }, guard: { warnings: 3, blocks: 0 } })
  assert.match(some[0].text, /\$12\.50/)
  assert.match(some[1].text, /2,000 tokens.*31\.0%/)
  assert.match(some[2].text, /82 out of 100/)
  assert.match(some[3].text, /3 warnings and 0 blocks/)
})
