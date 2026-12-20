import { test } from 'node:test'
import assert from 'node:assert/strict'
import { statusInfo, freshnessBadge, drillPage, signalRows, stateCounts, burnText, runsText, peopleText,
  filterOptions, alertRows, viewPath, usd, applicationPage } from './monitorView.js'

test('status is shape + colour + text; anything unknown reads as Unknown, never healthy', () => {
  const g = statusInfo('green', 'ok', 'fine')
  assert.equal(g.label, 'Healthy'); assert.equal(g.shape, '●'); assert.match(g.aria, /fine/)
  assert.equal(statusInfo('red').label, 'Action needed')
  for (const bad of [undefined, null, 'GREEN', 'ok', 42]) assert.equal(statusInfo(bad).id, 'unknown')
  assert.equal(statusInfo('amber').reason, 'facts_missing')
  const shapes = new Set(['green', 'unknown', 'amber', 'red'].map((s) => statusInfo(s).shape))
  assert.equal(shapes.size, 4)
})

test('freshness badge carries as_of and age; unknown when absent', () => {
  const b = freshnessBadge({ freshness: 'fresh', as_of: 0, facts_age_s: 3 })
  assert.equal(b.label, 'Fresh'); assert.match(b.title, /as of 00:00:00 UTC/); assert.match(b.title, /3s old/)
  assert.equal(freshnessBadge({}).id, 'unknown')
  assert.equal(freshnessBadge({ freshness: 'weird' }).id, 'unknown')
  assert.match(freshnessBadge({ freshness: 'aging', cache_stale: true }).title, /last good/)
})

test('drill links map one level down; malformed links are dropped', () => {
  assert.equal(drillPage('/api/monitor/departments/dep_a'), '/account/departments/dep_a/monitor')
  assert.equal(drillPage('/api/monitor/workspaces/ws_alpha'), '/w/ws_alpha/monitor')
  assert.equal(drillPage('/api/monitor/org'), '/account/monitor')
  assert.equal(drillPage('/api/monitor/workspaces/../x'), null)
  assert.equal(drillPage(null), null)
  assert.equal(applicationPage('app_1', 'ws_a'), '/w/ws_a/connect/applications?application=app_1')
})

test('signal rows keep the server order and list not-reported signals', () => {
  const r = signalRows({ signals: { budget: { status: 'amber', reason: 'budget_warn', explanation: '90%' },
    runs: { status: 'green', reason: 'runs_ok', explanation: '' } }, not_reported: ['identity'] })
  assert.deepEqual(r.rows.map((x) => x.key), ['budget', 'runs'])
  assert.equal(r.rows[0].label, 'Budget'); assert.equal(r.rows[0].id, 'amber')
  assert.deepEqual(r.notReported, ['Identity'])
  assert.deepEqual(signalRows(null), { rows: [], notReported: [] })
})

test('application states keep a fixed order with zeros', () => {
  const s = stateCounts({ application_states: { stale: 2 } })
  assert.equal(s.length, 7); assert.equal(s[0].key, 'awaiting_connection'); assert.equal(s.find((x) => x.key === 'stale').count, 2)
})

test('figures render as text; unknown money is never $0', () => {
  assert.equal(usd(null), null)
  assert.equal(burnText({ spent_micros: 9e6, limit_micros: 10e6, forecast_micros: 12e6 }), '$9.00 of $10.00 (90%) · forecast $12.00')
  assert.equal(burnText({ spent_micros: 1e6, limit_micros: null }), '$1.00 · no budget')
  assert.equal(runsText({ runs: 20, failed_runs: 3 }), '3 of 20 failed (15.0%)')
  assert.equal(runsText({ runs: 0, failed_runs: 0 }), 'no runs')
  assert.match(peopleText({ withheld: 'aggregate_only' }), /Withheld/)
  assert.match(peopleText({ members: 3, disabled_identities: 0, expiring_tokens: 1, withheld: null }), /3 members/)
})

test('dropdown options come from the server lists', () => {
  const o = filterOptions({ windows: ['24h', '7d', '30d'], severities: ['info', 'warning', 'critical'] })
  assert.deepEqual(o.windows.map((w) => w.value), ['24h', '7d', '30d'])
  assert.equal(o.severities[0].value, ''); assert.equal(o.severities.length, 4)
  assert.deepEqual(filterOptions(null).windows.map((w) => w.value), ['7d'])
})

test('alert rows: severity shape, subject and drill page', () => {
  const rows = alertRows([{ rule: 'budget_threshold', severity: 'critical', subject: { kind: 'workspace', id: 'ws_a' }, explanation: 'x' },
    { rule: 'application_stale', severity: 'warning', subject: { kind: 'application', id: 'app_1' } }], 'ws_a')
  assert.equal(rows[0].shape, '■'); assert.equal(rows[0].to, '/w/ws_a/monitor'); assert.equal(rows[0].rule, 'budget threshold')
  assert.equal(rows[1].to, '/w/ws_a/connect/applications?application=app_1')
  assert.deepEqual(alertRows(undefined), [])
})

test('view paths per level', () => {
  assert.equal(viewPath('org', null, '7d'), '/api/monitor/org?window=7d')
  assert.equal(viewPath('workspace', 'ws_a'), '/api/monitor/workspaces/ws_a')
  assert.equal(viewPath('nope', 'x'), null)
})

test('local mode: the org roll-up collapses to the one workspace', async () => {
  const { collapseLocal } = await import('./monitorView.js')
  const v = collapseLocal({ status: 'healthy', figures: { runs: 3 }, departments: [{ id: 'd' }], workspaces: [{ id: 'ws_default' }],
    drill_up: '/api/monitor/org', privacy_modes: { standard: 1 }, alerts: [] })
  assert.deepEqual(Object.keys(v).sort(), ['alerts', 'figures', 'name', 'status'])
  assert.equal(collapseLocal(null), null)
})

test('tracked alert rows: this view only, actions by state', async () => {
  const { trackedRows, ALERT_ACTIONS } = await import('./monitorView.js')
  const states = [
    { alert_key: 'a', scope_kind: 'workspace', scope_id: 'ws1', rule: 'r', severity: 'warning', state: 'open', subject_kind: 'application', subject_id: 'app1', version: 1 },
    { alert_key: 'b', scope_kind: 'workspace', scope_id: 'ws2', rule: 'r', severity: 'warning', state: 'acknowledged', subject_kind: 'application', subject_id: 'app2', version: 2 },
    { alert_key: 'c', scope_kind: 'workspace', scope_id: 'ws1', rule: 'r', severity: 'info', state: 'resolved', subject_kind: 'workspace', subject_id: 'ws1', version: 3 },
  ]
  assert.deepEqual(trackedRows(states, 'workspace', 'ws1').map(r => [r.key, r.actions]), [['a', ['acknowledge', 'resolve']]])
  assert.deepEqual(trackedRows(states, 'org').map(r => [r.key, r.actions]), [['a', ['acknowledge', 'resolve']], ['b', ['resolve']]])
  assert.ok(ALERT_ACTIONS.acknowledge.icon && ALERT_ACTIONS.acknowledge.tip && ALERT_ACTIONS.resolve.tip)
})

test('local mode: the org level is the Control tower, never the Account shell', () => {
  assert.equal(drillPage('/api/monitor/org', true), '/control-tower')
  assert.equal(drillPage('/api/monitor/org', false), '/account/monitor')
  assert.equal(drillPage('/api/monitor/workspaces/ws_a', true), '/w/ws_a/monitor', 'other levels are unchanged')
  const a = [{ rule: 'r', severity: 'warning', subject: { kind: 'org', id: 'o' } }]
  assert.equal(alertRows(a, null, true)[0].to, '/control-tower')
  assert.equal(alertRows(a, null)[0].to, '/account/monitor')
})
