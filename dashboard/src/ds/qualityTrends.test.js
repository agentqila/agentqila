import test from 'node:test'
import assert from 'node:assert/strict'
import * as q from './qualityTrends.js'
import { alertTarget, metricAlertHref } from './controlTower.js'

const view = {
  window: '7d', windows: ['24h', '7d', '30d'], default_margin: 0.1, default_min_n: 30,
  metrics: [{ metric: 'tool_success', label: 'Tool success', kind: 'proportion' }, { metric: 'task_completion', label: 'Task completion', kind: 'mean' }],
  defaults: { task_completion: { enabled: true, floor: 0.8 } }, agents: { billing: { task_completion: { floor: 0.9 } } },
  effective: [{ metric: 'tool_success', enabled: false, floor: null, source: 'default' }, { metric: 'task_completion', enabled: true, floor: 0.8, source: 'workspace' }],
  effective_by_agent: { billing: [{ metric: 'tool_success', enabled: false, floor: null, source: 'default' }, { metric: 'task_completion', enabled: true, floor: 0.9, source: 'agent' }] },
}

test('rows show the workspace value and, for an agent, its own value beating the default', () => {
  const ws = q.scopeRows(view, '')
  assert.equal(ws.find(r => r.metric === 'task_completion').floor, '80')
  const ag = q.scopeRows(view, 'billing').find(r => r.metric === 'task_completion')
  assert.deepEqual([ag.floor, ag.source], ['90', 'agent'])
  assert.equal(q.scopeRows(view, 'other').find(r => r.metric === 'task_completion').inherited, true)
})

test('the draft becomes a body: per cent to share, empty removes a field, an agent override is created and dropped when empty', () => {
  const b = q.draftBody(view, { '': { tool_success: { enabled: true, floor: '95', min_n: '50' } } })
  assert.deepEqual(b.defaults.tool_success, { enabled: true, floor: 0.95, min_n: 50 })
  assert.deepEqual(b.defaults.task_completion, { enabled: true, floor: 0.8 })
  const c = q.draftBody(view, { billing: { task_completion: { floor: '' } }, ops: { tool_success: { floor: '70' } } })
  assert.equal(c.agents.billing, undefined)
  assert.deepEqual(c.agents.ops, { tool_success: { floor: 0.7 } })
  assert.equal(view.defaults.tool_success, undefined)
})

test('a floor above 100 %, a margin out of range and a tiny minimum are named before saving', () => {
  assert.match(q.draftProblem(view, { '': { tool_success: { floor: '150' } } }), /between 0 and 100/)
  assert.match(q.draftProblem(view, { billing: { tool_success: { margin: '90' } } }), /1 and 50 points.*billing|billing/)
  assert.match(q.draftProblem(view, { '': { tool_success: { min_n: '2' } } }), /5 to 10000/)
  assert.equal(q.draftProblem(view, { '': { tool_success: { floor: '100', margin: '10', min_n: '30' } } }), '')
  assert.equal(q.hasChanges(view, {}, '7d'), false)
  assert.equal(q.hasChanges(view, {}, '30d'), true)
})

const pts = (vals) => vals.map((v, i) => ({ t: `2026-11-${String(10 + i).padStart(2, '0')}T00:00:00Z`, value: v, n: v == null ? 0 : 40, basis: 'mechanical', low_n: false, partial: false }))
const trend = (vals, extra = {}) => ({ metric: 'tool_success', points: pts(vals), threshold: { enabled: true, floor: 0.9 }, decision: null, ...extra })

test('a gap breaks the line: no segment crosses a missing day and no point is invented', () => {
  const m = q.chartModel(trend([0.95, 0.94, null, null, 0.7, 0.72]))
  assert.equal(m.segments.length, 2)
  assert.equal(m.dots.length, 4)
  assert.ok(m.threshold && m.threshold.floor === 0.9)
  assert.equal(m.bars.length, 4)
  assert.equal(q.chartModel(trend([null, null])).empty, true)
  assert.equal(q.chartModel({ points: [] }).empty, true)
})

test('a single point and a flat series still get a readable scale', () => {
  const m = q.chartModel(trend([0.5]))
  assert.equal(m.dots.length, 1)
  assert.equal(m.segments.length, 0)
  const flat = q.chartModel(trend([0.9, 0.9, 0.9], { threshold: { enabled: false } }))
  assert.ok(flat.ticks[2].y < flat.ticks[0].y)
  assert.equal(flat.threshold, null)
})

test('the badge says what the server decided and never decides', () => {
  const d = (decision, alert, explanation = 'because') => trend([0.5], { decision: { decision, alert, explanation } })
  assert.equal(q.decisionBadge(d('breach', true)).label, 'Below floor')
  assert.equal(q.decisionBadge(d('breach', true)).tone, 'bad')
  assert.equal(q.decisionBadge(d('breach', false)).label, 'Below floor, confirming')
  assert.equal(q.decisionBadge(d('degraded', true)).tone, 'warn')
  assert.equal(q.decisionBadge(d('not_enough_data', false)).label, 'Not enough data')
  assert.equal(q.decisionBadge(d('not_measured', false)).label, 'Not measured')
  assert.equal(q.decisionBadge(d('ok', false)).tone, 'ok')
  assert.equal(q.decisionBadge(trend([0.5], { threshold: { enabled: false } })).label, 'No threshold set')
  assert.equal(q.alertLabel({ state: 'acknowledged' }), 'Alert acknowledged')
  assert.equal(q.alertLabel({ state: 'none' }), '')
})

test('the trend URL and the alert drill-down lead to the metric evidence', () => {
  assert.equal(q.trendUrl({ metric: 'tool_success', agent: 'a b' }), '/api/eval/trends?metric=tool_success&window=28d&bucket=1d&agent=a+b')
  const subject = { kind: 'metric', id: 'ws_a:billing:task_completion' }
  assert.equal(metricAlertHref(subject), '/quality/results?metric=task_completion&agent=billing')
  assert.equal(metricAlertHref({ kind: 'metric', id: 'ws_a:all:tool_success' }, 'shared'), '/w/ws_a/quality/results?metric=tool_success')
  assert.equal(alertTarget({ rule: 'quality_degraded', subject }, { evaluation: '/quality' }), '/quality/results?metric=task_completion&agent=billing')
  assert.equal(alertTarget({ rule: 'quality_degraded', subject: { kind: 'metric', id: 'x' } }, { evaluation: '/quality' }), '/quality')
})

test('a quality reason on the Evaluation card leads to the trends, not the runs', async () => {
  const { groupSignals } = await import('./controlTower.js')
  const view = { status: 'amber', signals: { evaluation: { status: 'amber', reason: 'quality_degraded', explanation: 'Tool success fell 0.30 to 0.60 over the last 7d (n=120) from 0.90 (n=120) in the previous 7d.', configured: true } }, figures: {} }
  const a = groupSignals(view, { evaluation: '/quality' }).attention.find(x => x.key === 'evaluation')
  assert.deepEqual([a.action, a.to], ['See the quality trends', '/quality/results'])
  const unset = groupSignals({ status: 'green', signals: { evaluation: { status: 'green', reason: 'evaluation_none', explanation: 'No evaluation runs in this window.', configured: false } }, figures: {} }, { evaluation: '/quality' })
  assert.equal(unset.notSetUp.length, 1)
  const withData = groupSignals({ status: 'green', signals: { evaluation: { status: 'green', reason: 'evaluation_ok', explanation: '3 quality metric(s) measured', configured: true } }, figures: {} }, { evaluation: '/quality' })
  assert.deepEqual([withData.notSetUp.length, withData.healthy.length], [0, 1])
})
