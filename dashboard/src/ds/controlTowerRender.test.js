// Control tower page: the loading, error and data states, in local (collapsed) and shared mode. Effects do not run in a server
// render, so the answers are seeded through `initial`.
import test from 'node:test'
import assert from 'node:assert/strict'
import { renderEntry, P, text } from './ssrHarness.js'

const view = {
  name: 'Org', status: 'green', reason: 'ok', explanation: 'All fine', freshness: 'fresh', as_of: 1700000000, facts_age_s: 3,
  figures: { runs: 12, failed_runs: 0, denied: 0, would_deny: 0 }, signals: {}, alerts: [{ rule: 'budget_80', severity: 'warning', subject: { kind: 'org', id: 'o1' }, explanation: 'Budget at 80 %' }],
  departments: [], workspaces: [],
}

test('render: loading, error, data (local and shared)', async () => {
  const h = await renderEntry(`import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import ControlTowerView from ${P('components', 'ds', 'ControlTowerView.jsx')}
const R = (props) => renderToString(<MemoryRouter><ControlTowerView {...props} /></MemoryRouter>)
const view = ${JSON.stringify(view)}
console.log('@@' + JSON.stringify({
  loading: R({ collapsed: true }),
  error: R({ collapsed: true, initial: { error: 'This view needs an organization-wide role.' } }),
  localData: R({ collapsed: true, initial: { view } }),
  sharedData: R({ initial: { view, insightsFailed: true } }),
}))`)
  assert.match(text(h.loading), /Loading the roll-up/)
  assert.ok(!h.loading.includes('role="alert"'))
  assert.ok(h.error.includes('role="alert"') && text(h.error).includes('needs an organization-wide role'))
  assert.ok(!text(h.error).includes('Loading the roll-up'), 'an error is not shown beside a spinner')
  assert.ok(!text(h.localData).includes('Loading the roll-up') && h.localData.includes('data-testid="ct-tiles"'))
  assert.ok(h.localData.includes('href="/control-tower"') || !h.localData.includes('/account/monitor'), 'local mode never links the Account monitor')
  assert.ok(!h.localData.includes('/account/monitor'))
  assert.ok(text(h.sharedData).includes('Could not load the change log') && !text(h.sharedData).includes('Loading…'))
})
