import test from 'node:test'
import assert from 'node:assert/strict'
import { pagePattern, reportPageView, resetPageViews, setPageViewsEnabled } from './pageViews.js'

test('only route patterns are named: ids, query, hash and the workspace prefix never leave the browser', () => {
  assert.equal(pagePattern('/runs'), '/runs')
  assert.equal(pagePattern('/w/ws_a/runs?x=1#h'), '/runs')
  assert.equal(pagePattern('/runs/0f7e9a3c-1111-4222-8333-444455556666'), '/runs/:runId')
  assert.equal(pagePattern('/runs/0f7e9a3c-1111-4222-8333-444455556666/replay'), '/runs/:runId/replay')
  assert.equal(pagePattern('/runs/heatmap'), '/runs/heatmap')
  assert.equal(pagePattern('/runs/topology'), '/runs/topology')
  assert.equal(pagePattern('/runs/traces'), '/runs/traces')
  assert.equal(pagePattern('/runs/explore'), '/runs/explore')
  assert.equal(pagePattern('/runs/other'), '') // the earlier tab: redirected to Explore, never counted as a run id
  assert.equal(pagePattern('/incidents/inc_1'), '/incidents/:incidentId')
  assert.equal(pagePattern('/w/ws1/context-catalog/node-9/tab'), '/context-catalog/:nodeId')
  assert.equal(pagePattern('/account/users'), '')
  assert.equal(pagePattern('/admin/audit'), '')
  assert.equal(pagePattern('/nope/at/all'), '')
})

test('off sends nothing; on sends the pattern only; a failure is swallowed', async () => {
  const calls = []
  const api = (on) => ({ get: async () => ({ page_views: on }), post: async (p, b) => { calls.push([p, b]) } })
  resetPageViews()
  assert.equal(await reportPageView('/runs', api(false)), false)
  assert.deepEqual(calls, [])
  resetPageViews()
  assert.equal(await reportPageView('/runs', api(true)), true)
  assert.deepEqual(calls, [['/api/usage/page', { page: '/runs' }]])
  assert.equal(await reportPageView('', api(true)), false)
  resetPageViews()
  assert.equal(await reportPageView('/runs', { get: async () => { throw new Error('x') }, post: async () => {} }), false)
  setPageViewsEnabled(false)
  assert.equal(await reportPageView('/runs', api(true)), false)
  resetPageViews()
})
