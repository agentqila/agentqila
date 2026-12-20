import test from 'node:test'
import assert from 'node:assert/strict'
import { buildTopology, selectGraph, metricValue, fmtMetric, assignColumns, edgeText, subagentType, NODE_W, NODE_H } from './topologyModel.js'
import { layoutGraph, placeLabels, findOverlaps, edgeGeometry, fitView, zoomAt, visibleRect, PAD } from './topologyLayout.js'

const run = (id, o = {}) => ({ run_id: id, client: 'claude_code', model: 'claude-opus-4', requests: 10, cost_usd: 1, input_tokens: 100, output_tokens: 50, started_at: '2026-11-02T10:00:00Z', ended_at: '2026-11-02T10:01:00Z', errors: 0, ...o })
const ag = (id, o = {}) => ({ run_id: id, kind: 'subagent', parent_id: 'r1', agent_type: 'Explore', model: 'claude-haiku-4', requests: 4, cost_usd: 0.5, total_input_tokens: 80, output_tokens: 20, tool_calls: 5, tracked_tool_calls: 5, tool_errors: 1, duration_s: 30, status: 'done', ...o })

test('buildTopology: mains from runs, subagent types from trees, models and delegation edges, no double count of the main', () => {
  const runs = [run('r1'), run('r2', { client: 'codex', model: 'gpt-5' })]
  const trees = [{ run: runs[0], agents: [{ run_id: 'r1', kind: 'main', cost_usd: 99, requests: 99 }, ag('a1'), ag('a2', { agent_type: 'Plan', parent_id: 'a1' })] }]
  const g = buildTopology({ runs, trees })
  const by = id => g.nodes.find(x => x.id === id)
  assert.equal(by('main:claude_code').cost, 1) // the tree's own main row (99) is not added on top of the runs list
  assert.equal(by('type:Explore').runs, 1); assert.equal(by('type:Plan').requests, 4)
  assert.ok(by('model:claude-haiku-4')); assert.ok(by('model:gpt-5'))
  const d = g.edges.filter(e => e.kind === 'delegation')
  assert.deepEqual(d.map(e => `${e.from}>${e.to}`).sort(), ['main:claude_code>type:Explore', 'type:Explore>type:Plan'])
  assert.equal(g.hasTools, false)
})

test('buildTopology: tool rows attach to the owner; MCP tools fold into their server; unknown owners are skipped', () => {
  const runs = [run('r1')]
  const trees = [{ run: runs[0], agents: [ag('a1')] }]
  const rows = [{ run_id: 'a1', rows: [
    { run_id: 'a1', name: 'Read', server: '', group: 'tool', calls: 7, errors: 1, tracked_calls: 7, p95_ms: 120 },
    { run_id: 'a1', name: 'mcp__gh__search', server: 'gh', group: 'tool', calls: 3, errors: 0, tracked_calls: 3, p95_ms: 300 },
    { run_id: 'a1', name: '', server: 'gh', group: 'server', calls: 3, errors: 0, tracked_calls: 3, p95_ms: 300 },
    { run_id: 'ghost', name: 'Bash', server: '', group: 'tool', calls: 9, errors: 0, tracked_calls: 9, p95_ms: 1 }] }]
  const g = buildTopology({ runs, trees, toolRows: rows })
  assert.equal(g.nodes.find(x => x.id === 'tool:Read').calls, 7)
  assert.equal(g.nodes.find(x => x.id === 'tool:Bash'), undefined)
  assert.equal(g.nodes.find(x => x.id === 'tool:mcp__gh__search'), undefined)
  assert.equal(g.nodes.find(x => x.id === 'mcp:gh').tools.get('mcp__gh__search'), 3)
  assert.ok(g.edges.some(e => e.from === 'type:Explore' && e.to === 'tool:Read' && e.count === 7 && e.errors === 1))
})

test('metrics: null (not 0) where no source exists; latency means P95 for tools and average run time for agents', () => {
  const g = buildTopology({ runs: [run('r1')], trees: [{ run: run('r1'), agents: [ag('a1')] }], toolRows: [{ rows: [{ run_id: 'a1', name: 'Read', server: '', group: 'tool', calls: 2, errors: 0, tracked_calls: 2, p95_ms: 250 }] }] })
  const by = id => g.nodes.find(x => x.id === id)
  assert.equal(metricValue(by('model:claude-haiku-4'), 'latency'), null)
  assert.equal(metricValue(by('tool:Read'), 'cost'), null)
  assert.equal(metricValue(by('tool:Read'), 'latency'), 250)
  assert.equal(metricValue(by('type:Explore'), 'latency'), 30000)
  assert.equal(fmtMetric(null, 'cost'), '—'); assert.equal(fmtMetric(30000, 'latency'), '30.0 s'); assert.equal(fmtMetric(1.5, 'cost'), '$1.50')
  assert.equal(subagentType({ model: 'claude-haiku-4-20250101' }).label, 'subagent · haiku-4'); assert.ok(subagentType({}).derived)
})

test('selectGraph: cap keeps the top nodes by the metric and reports hidden; search and pins survive the cap; filters apply', () => {
  const trees = [{ run: run('r1'), agents: Array.from({ length: 12 }, (_, i) => ag(`a${i}`, { agent_type: `T${i}`, cost_usd: i, requests: 100 - i })) }]
  const g = buildTopology({ runs: [run('r1', { cost_usd: 50 })], trees })
  const s = selectGraph(g, { metric: 'cost', limit: 5, showTools: false, showMcp: false })
  assert.equal(s.nodes.length, 5); assert.ok(s.hidden > 0); assert.equal(s.nodes[0].id, 'main:claude_code')
  assert.ok(!s.nodes.some(x => x.id === 'type:T0'))
  assert.ok(selectGraph(g, { limit: 5, keep: ['type:T0'] }).nodes.some(x => x.id === 'type:T0'))
  const q = selectGraph(g, { limit: 3, q: 't0' })
  assert.ok(q.nodes.some(x => x.id === 'type:T0' && x.match)); assert.equal(q.matchCount, 1)
  assert.equal(selectGraph(g, { onlyLive: true }).nodes.length, 0)
  const flagged = selectGraph(buildTopology({ runs: [run('r1')], trees: [{ run: run('r1'), agents: [ag('a1', { status: 'failed' }), ag('a2', { agent_type: 'Plan' })] }] }), { onlyFlagged: true })
  assert.deepEqual(flagged.nodes.map(x => x.id), ['type:Explore'])
  assert.equal(edgeText({ kind: 'delegation', count: 3, cost: 2.5, failed: 1 }), '×3 · $2.50 · 1 failed')
})

test('assignColumns: main, types by depth, tools, models; cycles terminate', () => {
  const nodes = [{ id: 'm', kind: 'main' }, { id: 'a', kind: 'type' }, { id: 'b', kind: 'type' }, { id: 't', kind: 'tool' }, { id: 'x', kind: 'model' }]
  const edges = [{ kind: 'delegation', from: 'm', to: 'a' }, { kind: 'delegation', from: 'a', to: 'b' }]
  const c = assignColumns(nodes, edges)
  assert.ok(assignColumns(nodes, [...edges, { kind: 'delegation', from: 'b', to: 'a' }]).size === 5)
  assert.deepEqual(['m', 'a', 'b', 't', 'x'].map(i => c.get(i)), [0, 1, 2, 3, 4])
  const noTools = assignColumns(nodes.filter(x => x.id !== 't'), edges)
  assert.equal(noTools.get('x'), 3)
})

// synthetic dense graph: 6 mains, 40 types in chains, 60 tools, 8 MCP, 12 models, expanded clusters of different heights
function dense() {
  const nodes = []; const edges = []
  const add = (id, kind, col, h = NODE_H) => nodes.push({ id, kind, col, w: NODE_W, h })
  for (let i = 0; i < 6; i++) add(`m${i}`, 'main', 0)
  for (let i = 0; i < 40; i++) { add(`t${i}`, 'type', 1 + (i % 3), i % 5 === 0 ? NODE_H + 9 * 18 + 8 : NODE_H); edges.push({ kind: 'delegation', from: i < 6 ? `m${i}` : `t${i - 6}`, to: `t${i}`, count: 1 + i }) }
  for (let i = 0; i < 68; i++) { add(`x${i}`, i < 60 ? 'tool' : 'mcp', 4); edges.push({ kind: 'tool', from: `t${i % 40}`, to: `x${i}`, count: 3 + (i % 7) }, { kind: 'tool', from: `m${i % 6}`, to: `x${i}`, count: 2 }) }
  for (let i = 0; i < 12; i++) { add(`d${i}`, 'model', 5); edges.push({ kind: 'model', from: `t${i}`, to: `d${i}`, count: 9 }, { kind: 'model', from: `t${i}`, to: `d${(i + 1) % 12}`, count: 4 }) }
  edges.push({ kind: 'delegation', from: 't1', to: 't1', count: 2 }) // self loop
  return { nodes, edges }
}

test('layoutGraph: no two node boxes intersect in a dense graph, and everything sits inside the bounds', () => {
  const { nodes, edges } = dense()
  const lay = layoutGraph(nodes, edges)
  const rects = Object.entries(lay.pos).map(([id, p]) => ({ id, ...p }))
  assert.equal(rects.length, nodes.length)
  assert.deepEqual(findOverlaps(rects), [])
  assert.deepEqual(findOverlaps(rects, 8), []) // and keep a visible gap
  for (const r of rects) { assert.ok(r.x >= PAD && r.y >= PAD); assert.ok(r.x + r.w <= lay.width - PAD + 0.01 && r.y + r.h <= lay.height - PAD + 0.01) }
  // columns are strictly left to right
  const colMax = []; const colMin = []
  rects.forEach(r => { colMax[r.col] = Math.max(colMax[r.col] ?? -1, r.x + r.w); colMin[r.col] = Math.min(colMin[r.col] ?? 1e9, r.x) })
  for (let c = 1; c < colMin.length; c++) assert.ok(colMin[c] > colMax[c - 1])
})

test('placeLabels: placed edge labels touch neither a node nor each other; the rest are left for hover', () => {
  const { nodes, edges } = dense()
  const lay = layoutGraph(nodes, edges)
  const es = edges.map((e, i) => ({ ...e, id: `e${i}`, text: `×${e.count} · $${(e.count * 1.25).toFixed(2)}` }))
  const { placed, skipped } = placeLabels(es, lay.pos)
  const labels = Object.entries(placed).map(([id, r]) => ({ id, ...r }))
  assert.ok(labels.length > 10)
  assert.equal(labels.length + skipped.length, es.length)
  assert.deepEqual(findOverlaps(labels), [])
  const rects = Object.entries(lay.pos).map(([id, p]) => ({ id, ...p }))
  for (const l of labels) for (const r of rects) assert.equal(findOverlaps([l, r]).length, 0, `${l.id} on ${r.id}`)
})

test('edgeGeometry: a self loop stays in the gutter right of its node (inside the canvas)', () => {
  const lay = layoutGraph([{ id: 'a', col: 0, w: NODE_W, h: NODE_H }, { id: 'b', col: 1, w: NODE_W, h: NODE_H }], [{ from: 'a', to: 'b' }])
  const g = edgeGeometry(lay.pos.a, lay.pos.a)
  assert.ok(g.loop); assert.ok(g.x1 + 38 < lay.pos.b.x)
})

test('viewport: fit never zooms in past 1, zoomAt keeps the pointer fixed, visibleRect round-trips', () => {
  const f = fitView({ width: 2000, height: 1000 }, { w: 1000, h: 500 })
  assert.ok(f.k < 0.5 && f.k >= 0.15)
  assert.equal(fitView({ width: 100, height: 100 }, { w: 1000, h: 500 }).k, 1)
  const v = { k: 1, x: 10, y: 20 }
  const z = zoomAt(v, 2, 300, 200)
  assert.equal((300 - z.x) / z.k, (300 - v.x) / v.k)
  const r = visibleRect(z, { w: 600, h: 400 })
  assert.equal(r.w, 300)
})
