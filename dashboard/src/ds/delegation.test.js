import test from 'node:test'
import assert from 'node:assert/strict'
import {
  fmtCost, timeText, nodeLine, parallelLabel, parallelGroups, orchestratorText, figuresByRun, headline, coverageNotes,
  NO_SUBAGENTS, UNKNOWN, shapeNotes, typeRows, summaryColumns, summaryHeadline,
} from './delegation.js'
import { planClause } from './planPanel.js'

const t = { wall_ms: 190000, model_ms: 114000, tool_ms: 47500, idle_ms: 28500, running: false }

test('node label: cost, time and the model / tools / idle split', () => {
  assert.equal(nodeLine({ self_cost_usd: 0.42, self_time: t }), '$0.42 · 3m 10s (model 60% / tools 25% / idle 15%)')
})

test('an unknown figure is a dash, never 0', () => {
  assert.equal(nodeLine({ self_cost_usd: 0.42, self_time: null }), '$0.42 · —')
  assert.equal(fmtCost(null), UNKNOWN)
  assert.equal(timeText({ wall_ms: 5000 }), '5.0s')
  assert.equal(timeText({ wall_ms: 5000, running: true }), '5.0s (running)')
})

test('parallel groups render "3 in parallel", widest first', () => {
  assert.equal(parallelLabel(3), '3 in parallel')
  const root = { parallel_groups: [2], children: [{ parallel_groups: [3], children: [] }] }
  assert.deepEqual(parallelGroups(root), ['3 in parallel', '2 in parallel'])
})

test('orchestrator share', () => {
  assert.equal(orchestratorText(0.38), 'orchestrator 38% of cost')
  assert.equal(orchestratorText(null), 'orchestrator — of cost')
})

test('headline: sub-agents, parallel width, their cost share and the plan clause', () => {
  const d = { available: true, subagents: 4, orchestrator_share: 0.38, root: { parallel_groups: [3], children: [] } }
  const plan = { recorded: true, snapshots: [{ kind: 'todo', items: 5, completed: 3, in_progress: 1 }], metrics: {} }
  assert.equal(headline(d, plan, planClause), '4 sub-agents (3 in parallel) cost 62% of this run; plan 3/5 done')
  assert.equal(headline(d, { recorded: false }, planClause),
    '4 sub-agents (3 in parallel) cost 62% of this run; plan not recorded for this run')
})

test('a single-node tree says no sub-agents used', () => {
  const d = { available: true, subagents: 0, orchestrator_share: 1, root: { run_id: 'r', children: [] } }
  assert.equal(headline(d), NO_SUBAGENTS)
})

test('figures by run id cover every node', () => {
  const root = { run_id: 'a', self_cost_usd: 1, self_time: null, children: [{ run_id: 'b', self_cost_usd: 0.004, self_time: t, children: [] }] }
  const m = figuresByRun({ root })
  assert.equal(m.a, '$1.00 · —')
  assert.match(m.b, /^<\$0\.01 · 3m 10s/)
})

test('truncated, redone_partial, roots_dropped and redacted are separate notes', () => {
  const codes = d => coverageNotes(d).map(n => n.code)
  assert.deepEqual(codes({}), [])
  assert.deepEqual(codes({ truncated: true }), ['truncated'])
  assert.deepEqual(codes({ redone_partial: true }), ['redone_partial'])
  assert.deepEqual(codes({ roots_dropped: 2 }), ['roots_dropped'])
  assert.deepEqual(codes({ truncated: true, redone_partial: true, roots_dropped: 1, redacted_descendants: 1 }),
    ['truncated', 'roots_dropped', 'redone_partial', 'redacted'])
  assert.doesNotMatch(coverageNotes({ redone_partial: true })[0].text, /truncat/)
  assert.match(coverageNotes({ redacted_descendants: 2, redacted_note: 'left out together with their subtrees' })[0].text, /^2 left out/)
})

test('shape notes: orphans and depth limit, only when non-zero', () => {
  assert.deepEqual(shapeNotes({ orphans: 0, truncated_nodes: 0 }), [])
  assert.equal(shapeNotes({ orphans: 2, truncated_nodes: 1 }).length, 2)
})

test('types table: under 5 runs the verdict is "too few runs", never a flag', () => {
  const rows = typeRows([
    { label: 'explore', runs: 4, median_cost: 0.5, total_cost: 2, median_wall_ms: 1000, tool_error_rate: 0.5, redo_rate: 0.25, flag: 'costly_for_results' },
    { label: 'search', runs: 6, median_cost: 1, total_cost: 6, median_wall_ms: null, tool_error_rate: 0, redo_rate: 0, flag: 'costly_for_results' },
    { label: 'plan', runs: 9, median_cost: 1, total_cost: 9, median_wall_ms: 5000, tool_error_rate: 0, redo_rate: 0, flag: null },
  ])
  assert.equal(rows[0].verdict, 'too few runs')
  assert.equal(rows[1].verdict, 'costly for the results it gave')
  assert.equal(rows[1].wall, UNKNOWN)
  assert.equal(rows[2].verdict, '—')
})

test('summary: planned share carries the not-recorded note while the recorder is off', () => {
  const d = { per_client: { codex: { runs: 3, delegating_runs: 0, median_depth: null, planned_share: null, planned_share_note: 'not recorded', median_completion: null, replans_per_run: 0 } } }
  const rows = Object.fromEntries(summaryColumns(d)[0].rows)
  assert.equal(rows['Runs with a plan'], '— (not recorded)')
  assert.equal(rows['Median depth'], '—')
  assert.equal(summaryHeadline(d), '0 of 3 runs used sub-agents')
  assert.equal(summaryHeadline({ per_client: {} }), '')
})

test('a dropped-families note stands apart from the truncated one', () => {
  const n = coverageNotes({ truncated: true, roots_dropped: 3 })
  assert.deepEqual(n.map(x => x.code), ['truncated', 'roots_dropped'])
  assert.match(n[1].text, /^3 whole families/)
})
