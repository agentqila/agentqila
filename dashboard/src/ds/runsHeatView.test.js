import test from 'node:test'
import assert from 'node:assert/strict'
import { heatGrid } from './runsHeat.js'
import { COMPARE_BUCKETS, COMPARE_GROUPS, axisHead, compareFlagLegend, compareRows, diffAria, diffText, effectiveMode, levelDiffRow,
  requestSeries, runStateWord, runsHeadline, selectionNote, sharedAxis } from './runsHeatView.js'
import { REGISTER, registerProblems } from './capture/registry.js'

const H = 3600e3
const T0 = Date.UTC(2026, 10, 2, 0, 0, 0)
const iso = (h) => new Date(T0 + h * H).toISOString()
const run = (id, s, e, o = {}) => ({ run_id: id, client: 'claude-code', started_at: iso(s), family_ended_at: iso(e), total_cost_usd: 2, total_warnings: 1, errors: 0, ...o })

test('state word comes from the proxy active flag', () => {
  assert.equal(runStateWord({ active: { expires_in_s: 30 } }), 'Active'); assert.equal(runStateWord({ active: null }), 'Finished'); assert.equal(runStateWord({}), 'Finished')
})

test('heatGrid rows carry live and every run id of the row', () => {
  const g = heatGrid([run('a', 1, 2, { active: { expires_in_s: 5 } }), run('b', 1, 2)], { sinceMs: T0, untilMs: T0 + 4 * H })
  assert.equal(g.rows[0].live, true); assert.deepEqual(g.rows[0].allRunIds, ['a', 'b'])
  const none = heatGrid([run('c', 1, 2)], { sinceMs: T0, untilMs: T0 + 4 * H })
  assert.equal(none.rows[0].live, false)
})

test('headline: counts, money, warnings, errors, active and the busiest cell', () => {
  const runs = [run('a', 1, 3, { active: { expires_in_s: 1 }, errors: 2 }), run('b', 2, 2, { client: 'cursor' })]
  const g = heatGrid(runs, { sinceMs: T0, untilMs: T0 + 5 * H })
  const s = runsHeadline(runs, g, '7 days')
  assert.match(s, /^2 runs in the last 7 days by 2 agents\. \$4\.00, 2 warnings, 2 errors\. 1 active now\. Busiest: claude-code, /)
  assert.equal(runsHeadline([], g, '7 days'), '')
  assert.match(runsHeadline([run('a', 1, 1)], null, '24h'), /^1 run in the last 24h by 1 agent\./)
})

test('shared axis spans the ticked runs in equal buckets; empty input gives no buckets', () => {
  const ax = sharedAxis([run('a', 0, 10), run('b', 5, 24)], COMPARE_BUCKETS)
  assert.equal(ax.buckets.length, 24); assert.equal(ax.start, T0); assert.ok(ax.buckets[23].end >= T0 + 24 * H)
  assert.equal(sharedAxis([], 24).buckets.length, 0)
})

test('request series: counts, cost, warnings (warned or blocked) and errors land in their bucket; outside rows are skipped', () => {
  const ax = sharedAxis([run('a', 0, 24)], 24)
  const s = requestSeries([{ created_at: iso(0.5), cost_usd: 1 }, { created_at: iso(0.6), cost_usd: 0.5, warned: true }, { created_at: iso(5.5), blocked: true, error: true },
    { created_at: iso(-3) }, { created_at: 'bad' }, null], ax)
  assert.equal(s.activity[0], 2); assert.equal(s.cost[0], 1.5); assert.equal(s.warnings[0], 1); assert.equal(s.activity[5], 1); assert.equal(s.errors[5], 1); assert.equal(s.warnings[5], 1)
  assert.equal(s.activity.reduce((a, b) => a + b, 0), 3)
  assert.equal(requestSeries([], { buckets: [] }).activity.length, 0)
})

test('compare rows: one per run, or summed by agent; namespace grouping is disabled with a capture id', () => {
  const ax = sharedAxis([run('a', 0, 4), run('b', 0, 4)], 4)
  const mk = (r, at) => ({ run: r, series: requestSeries(at.map((h) => ({ created_at: iso(h), cost_usd: 1 })), ax) })
  const items = [mk(run('a', 0, 4, { agent_name: 'planner' }), [0, 0.1]), mk(run('b', 0, 4, { agent_name: 'planner', active: {} }), [3]), mk(run('c', 0, 4, { agent_name: 'coder' }), [2])]
  const byRun = compareRows(items, 'run', (r) => r.run_id, 4)
  assert.equal(byRun.length, 3); assert.equal(byRun[1].name, 'b (live)')
  const byAgent = compareRows(items, 'agent', (r) => r.run_id, 4)
  assert.equal(byAgent.length, 2); const p = byAgent.find((x) => x.key === 'planner')
  assert.equal(p.runCount, 2); assert.equal(p.live, true); assert.match(p.name, /planner \(live\) · 2 runs/); assert.equal(p.series.activity.reduce((a, b) => a + b, 0), 3)
  const ns = COMPARE_GROUPS.find((g) => g.id === 'ns'); assert.equal(ns.disabled, true); assert.equal(ns.capture, 'rsh-namespace')
  assert.ok(REGISTER.some((e) => e.id === ns.capture))
})

test('difference row in levels: positive when A is higher, negative when B is, zero when equal', () => {
  const a = { activity: [4, 0, 2], cost: [0, 0, 0], warnings: [0, 0, 0], errors: [0, 0, 0] }
  const b = { activity: [0, 4, 2], cost: [0, 0, 0], warnings: [0, 0, 0], errors: [0, 0, 0] }
  assert.deepEqual(levelDiffRow(a, b, 'activity'), [4, -4, 0])
  assert.equal(diffText(2), '+2'); assert.equal(diffText(-1), '-1'); assert.equal(diffText(0), '0')
  assert.match(diffAria(2, '10:00'), /A higher by 2/); assert.match(diffAria(-3, '10:00'), /B higher by 3/); assert.match(diffAria(0, '10:00'), /same level/)
})

test('selection note and effective mode: compare needs exactly two', () => {
  assert.match(selectionNote(3, 'diff'), /needs exactly 2 selected: showing side by side/)
  assert.match(selectionNote(2, 'diff'), /Compare 2 runs is available/); assert.match(selectionNote(1, 'side'), /Select exactly 2/)
  assert.equal(effectiveMode(2, 'diff'), 'diff'); assert.equal(effectiveMode(3, 'diff'), 'side'); assert.equal(effectiveMode(2, 'side'), 'side')
  assert.match(compareFlagLegend(true), /A or B higher by n levels/); assert.match(compareFlagLegend(false), /still running/)
})

test('axis head shows the date at the first column and at a day change', () => {
  const ax = sharedAxis([run('a', 0, 72)], 12)
  assert.match(axisHead(ax, 0), /[A-Za-z]{3} \d+ \d\d:\d\d/)
  const days = ax.buckets.map((_, i) => axisHead(ax, i))
  assert.ok(days.filter((d) => /[A-Za-z]{3} \d/.test(d)).length >= 2); assert.equal(axisHead(ax, 99), '')
})

test('register has the Runs heatmap items', () => {
  assert.deepEqual(registerProblems(), [])
  for (const id of ['rsh-hourly-rollup', 'rsh-namespace', 'rsh-newpair', 'rsh-a2a-window', 'run-anomaly-flag']) assert.ok(REGISTER.some((e) => e.id === id), id)
})
