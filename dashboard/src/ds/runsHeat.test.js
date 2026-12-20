import test from 'node:test'
import assert from 'node:assert/strict'
import { heatGrid, bucketStarts, compareLanes, diffRuns, delegation, delegationMatrix, runsWithDelegation, fmtCell, MAX_COLS } from './runsHeat.js'
import { buildToolGraph, callouts, metricValue, fmtMetric, serverTools, layout, MAX_TOOL_NODES } from './toolGraph.js'

const H = 3600e3
const T0 = Date.UTC(2026, 10, 2, 0, 0, 0)
const run = (id, startH, endH, o = {}) => ({ run_id: id, client: 'claude-code', started_at: new Date(T0 + startH * H).toISOString(),
  family_ended_at: new Date(T0 + endH * H).toISOString(), total_cost_usd: 1, total_warnings: 0, errors: 0, ...o })

test('heatGrid: activity counts runs live in each hour; cost lands at the start hour', () => {
  const runs = [run('a', 1, 3), run('b', 2, 2, { total_cost_usd: 2.5 })]
  const a = heatGrid(runs, { metric: 'activity', bucket: 'hour', sinceMs: T0, untilMs: T0 + 5 * H })
  assert.equal(a.rows.length, 1)
  assert.deepEqual(a.rows[0].cells.map(c => c.value), [0, 1, 2, 1, 0, 0])
  assert.equal(a.max, 2)
  const c = heatGrid(runs, { metric: 'cost', bucket: 'hour', sinceMs: T0, untilMs: T0 + 5 * H })
  assert.deepEqual(c.rows[0].cells.map(x => x.value), [0, 1, 2.5, 0, 0, 0])
  assert.deepEqual(c.rows[0].cells[2].runIds, ['b'])
})

test('heatGrid: runs outside the window are counted, not placed; empty data has hasData false', () => {
  const g = heatGrid([run('old', -50, -49, { total_warnings: 3 })], { metric: 'warnings', sinceMs: T0, untilMs: T0 + 2 * H })
  assert.equal(g.outside, 1); assert.equal(g.hasData, false)
  assert.equal(heatGrid([], { sinceMs: T0, untilMs: T0 + H }).hasData, false)
})

test('heatGrid: rows switch by client / run / model and sort by total', () => {
  const runs = [run('a', 0, 0, { client: 'x', model: 'claude-opus' }), run('b', 0, 0, { client: 'y' }), run('c', 1, 1, { client: 'y' })]
  const g = heatGrid(runs, { rowBy: 'client', sinceMs: T0, untilMs: T0 + 2 * H })
  assert.deepEqual(g.rows.map(r => r.key), ['y', 'x'])
  assert.equal(heatGrid(runs, { rowBy: 'run', sinceMs: T0, untilMs: T0 + 2 * H }).rows.length, 3)
  assert.ok(heatGrid(runs, { rowBy: 'model', sinceMs: T0, untilMs: T0 + 2 * H }).rows.some(r => r.key === 'opus'))
})

test('bucketStarts caps the column count to the newest', () => {
  assert.equal(bucketStarts(T0, T0 + 500 * H, 'hour').length, MAX_COLS)
  assert.equal(bucketStarts(T0, T0 + 500 * H, 'hour').at(-1), T0 + 500 * H)
})

test('fmtCell blanks empty cells and formats cost', () => {
  assert.equal(fmtCell(0, 'cost'), ''); assert.equal(fmtCell(0.456, 'cost'), '$0.46'); assert.equal(fmtCell(3, 'activity'), '3')
})

test('compareLanes: one shared axis, percent offsets', () => {
  const l = compareLanes([run('a', 0, 2), run('b', 1, 4)])
  assert.equal(l.maxMs - l.minMs, 4 * H)
  assert.equal(l.lanes[0].left, 0); assert.equal(l.lanes[1].left, 25); assert.equal(l.lanes[1].width, 75)
  assert.deepEqual(compareLanes([]).lanes, [])
})

test('diffRuns: B minus A, pct null without a base, missing fields skipped', () => {
  const d = diffRuns({ turns: 10, total_cost_usd: 0, duration_s: 100 }, { turns: 15, total_cost_usd: 2, duration_s: 50 })
  const by = Object.fromEntries(d.map(x => [x.key, x]))
  assert.equal(by.turns.delta, 5); assert.equal(by.turns.pct, 50)
  assert.equal(by.total_cost_usd.pct, null); assert.equal(by.duration_s.delta, -50)
  assert.equal(by.subagents, undefined)
})

const tree = (id, kids) => ({ run: { run_id: id, client: 'claude-code' }, agents: [
  { run_id: id, kind: 'main', cost_usd: 1 },
  ...kids.map((k, i) => ({ run_id: `${id}-${i}`, kind: k.kind || 'subagent', agent_type: k.type, parent_id: k.parent || id, cost_usd: 0.5, status: k.status, running: k.running })),
] })

test('delegation: counts per delegator -> delegatee, skips side calls, marks live', () => {
  const g = delegation([tree('r1', [{ type: 'Explore' }, { type: 'Explore', running: true }, { kind: 'side' }]), tree('r2', [{ type: 'Explore', status: 'failed' }, { type: 'Plan', parent: 'r2-0' }])])
  const e = g.edges.find(x => x.to === 'Explore')
  assert.equal(e.count, 3); assert.equal(e.failed, 1); assert.equal(e.cost, 1.5)
  assert.ok(g.edges.find(x => x.from === 'Explore' && x.to === 'Plan'))
  assert.equal(g.nodes.find(x => x.id === 'Explore').live, true)
  assert.equal(g.nodes.find(x => x.id === 'Plan').live, false)
  const m = delegationMatrix(g.edges)
  assert.equal(m.max, 3); assert.ok(m.rows.includes('main · claude-code')); assert.deepEqual(m.cols.sort(), ['Explore', 'Plan'])
  assert.deepEqual(delegation([]).edges, [])
})

test('runsWithDelegation keeps runs with subagents, most first', () => {
  const r = runsWithDelegation([{ run_id: 'a', subagents: 1 }, { run_id: 'b', subagents: 0 }, { run_id: 'c', subagents: 4 }], 5)
  assert.deepEqual(r.map(x => x.run_id), ['c', 'a'])
})

const agents = [{ run_id: 'm', kind: 'main', depth: 0, cost_usd: 1.2, status: 'ok' }, { run_id: 's', kind: 'subagent', depth: 1, parent_id: 'm', name: 'Explore', cost_usd: 0.3 }]
const rows = [
  { run_id: 'm', name: 'Bash', server: '', group: 'tool', calls: 10, open: 0, p50_ms: 20, p95_ms: 90, p99_ms: 120, max_ms: 130, errors: 2, tracked_calls: 10 },
  { run_id: 's', name: 'Bash', server: '', group: 'tool', calls: 5, open: 0, p50_ms: 30, p95_ms: 400, p99_ms: 500, max_ms: 500, errors: 0, tracked_calls: 5 },
  { run_id: 'm', name: 'mcp__gh__issue', server: 'gh', group: 'tool', calls: 3, open: 0, p50_ms: 5, p95_ms: 6, p99_ms: 7, max_ms: 7, errors: 0, tracked_calls: 0 },
  { run_id: 'm', name: '', server: 'gh', group: 'server', calls: 3, open: 0, p50_ms: 5, p95_ms: 6, p99_ms: 7, max_ms: 7, errors: 0, tracked_calls: 0 },
]

test('buildToolGraph: tools merged across agents, MCP tools folded into their server, delegation edge kept', () => {
  const g = buildToolGraph(rows, agents)
  const bash = g.nodes.find(x => x.id === 'tool:Bash')
  assert.equal(bash.calls, 15); assert.equal(bash.p95_ms, 400); assert.equal(bash.errors, 2); assert.equal(bash.tracked_calls, 15)
  assert.ok(g.nodes.find(x => x.id === 'mcp:gh')); assert.ok(!g.nodes.find(x => x.id === 'tool:mcp__gh__issue'))
  assert.ok(g.edges.find(e => e.type === 'delegate' && e.from === 'm' && e.to === 's'))
  assert.equal(g.edges.filter(e => e.type === 'call').length, 3)
  assert.deepEqual(serverTools(rows, 'gh').map(t => t.name), ['mcp__gh__issue'])
})

test('metrics: no source is null, never 0; error rate only over tracked calls', () => {
  const g = buildToolGraph(rows, agents)
  const mcp = g.nodes.find(x => x.id === 'mcp:gh'); const bash = g.nodes.find(x => x.id === 'tool:Bash')
  assert.equal(metricValue(mcp, 'errors'), null)
  assert.equal(metricValue(bash, 'cost'), null); assert.equal(metricValue(bash, 'quality'), null)
  assert.equal(metricValue(g.nodes.find(x => x.id === 'm'), 'cost'), 1.2)
  assert.ok(Math.abs(metricValue(bash, 'errors') - 2 / 15) < 1e-9)
  assert.equal(fmtMetric(null, 'quality'), 'not scored'); assert.equal(fmtMetric(null, 'p95'), 'needs data')
  assert.equal(fmtMetric(1500, 'p95'), '1.5 s'); assert.equal(fmtMetric(0.25, 'errors'), '25%')
})

test('callouts: slowest by P95, error-prone by rate; none when nothing qualifies', () => {
  const g = buildToolGraph(rows, agents)
  const c = callouts(g)
  assert.equal(c.slowest.id, 'tool:Bash'); assert.equal(c.errorProne.id, 'tool:Bash')
  const none = callouts(buildToolGraph([], agents))
  assert.equal(none.slowest, null); assert.equal(none.errorProne, null)
})

test('buildToolGraph caps tool nodes and reports the rest; layout places every node', () => {
  const many = Array.from({ length: MAX_TOOL_NODES + 5 }, (_, i) => ({ run_id: 'm', name: `t${i}`, server: '', group: 'tool', calls: i + 1, open: 0, errors: 0, tracked_calls: 0 }))
  const g = buildToolGraph(many, agents)
  assert.equal(g.hidden, 5); assert.equal(g.nodes.filter(x => x.type === 'tool').length, MAX_TOOL_NODES)
  const l = layout(g)
  assert.ok(g.nodes.every(x => l.pos[x.id]))
})

test('topologyLayout: columns follow delegation depth, survive a cycle', async () => {
  const { topologyLayout } = await import('./runsHeat.js')
  const g = delegation([tree('r1', [{ type: 'Explore' }, { type: 'Plan', parent: 'r1-0' }])])
  const l = topologyLayout(g)
  const x = id => l.pos[id].x
  assert.ok(x('main · claude-code') < x('Explore') && x('Explore') < x('Plan'))
  const cyc = topologyLayout({ nodes: [{ id: 'a' }, { id: 'b' }], edges: [{ from: 'a', to: 'b' }, { from: 'b', to: 'a' }] })
  assert.ok(cyc.pos.a && cyc.pos.b)
  assert.deepEqual(topologyLayout({ nodes: [], edges: [] }).pos, {})
})
