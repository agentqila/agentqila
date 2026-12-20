// The real react-router ranking over the app's real route list: a static tab path must beat a dynamic route that would also match
// (`incidents/:incidentId`, `runs/:runId`, and, in a workspace, `settings/:tab`).
import test from 'node:test'
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { matchRoutes } from 'react-router-dom'
import { routesOf } from '../../scripts/ia-harvest.mjs'

const SRC = fileURLToPath(new URL('..', import.meta.url))
const pagePaths = routesOf(SRC).map((r) => r.path.slice(1)).filter((p) => p && !p.startsWith('admin'))
// the workspace route list of App.jsx: the page routes, then the workspace-only routes
const ws = [...pagePaths, 'explore', 'explore/:nodeId', 'explore/:nodeId/:tab', 'settings', 'settings/:tab', 'tools', 'agents', 'projects'].map((path) => ({ path }))
const hit = (routes, url) => (matchRoutes(routes, url) || []).map((m) => m.route.path).pop()

test('in a workspace /settings/audit beats settings/:tab, and so do its tabs; the workspace settings tabs still reach :tab', () => {
  assert.equal(hit(ws, '/settings/audit'), 'settings/audit')
  assert.equal(hit(ws, '/settings/audit/compliance'), 'settings/audit/compliance')
  assert.equal(hit(ws, '/settings/audit/admin'), 'settings/audit/admin')
  for (const tab of ['general', 'members', 'catalogs', 'tokens']) assert.equal(hit(ws, `/settings/${tab}`), 'settings/:tab')
})

test('merged-page tab paths beat the dynamic routes next to them', () => {
  assert.equal(hit(ws, '/incidents/feed'), 'incidents/feed')
  assert.equal(hit(ws, '/incidents/agent'), 'incidents/agent')
  assert.equal(hit(ws, '/incidents/inc-9'), 'incidents/:incidentId')
  assert.equal(hit(ws, '/runs/heatmap'), 'runs/heatmap')
  for (const p of ['cost', 'cost/limits', 'cost/agents', 'quality/runs', 'guard/alerts', 'debug/step']) assert.equal(hit(ws, `/${p}`), p)
})
