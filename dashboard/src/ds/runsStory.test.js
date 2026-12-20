import test from 'node:test'
import assert from 'node:assert/strict'
import { runsTabStory, RUNS_TAB_ACTION } from './runsStory.js'
import { checkSource } from '../../scripts/page-contract.mjs'
import { readFileSync } from 'node:fs'

const id = (n) => `${String(n).repeat(8)}-1111-4111-8111-111111111111`
const at = (h) => `2026-11-09T${String(h).padStart(2, '0')}:10:00Z`
const runs = [
  // GET /api/runs answers ROOT runs only (server.query_runs), each with its `subagents` count
  { run_id: id(1), client: 'claude-code', started_at: at(9), guard_blocks: 1, subagents: 1 },
  { run_id: id(2), client: 'claude-code', started_at: at(9) },
  { run_id: id(3), client: 'codex', started_at: at(9), total_warnings: 2, subagents: 4 },
  { run_id: id(4), client: 'claude-code', started_at: at(14) },
]

test('list: flagged runs, the client with most of them, and the worst run as the action', () => {
  const s = runsTabStory('list', { runs })
  assert.equal(s.text, '2 of 4 runs in the last 24 hours had a warning or a guard stop; 1 in claude-code.')
  assert.equal(s.tone, 'warn')
  assert.deepEqual(s.entity, { kind: 'run', id: id(1) })
})

test('heatmap: the busiest hour; topology: roots, sub-agents and the deepest chain', () => {
  const h = runsTabStory('heatmap', { runs })
  // the heatmap page labels its columns in the viewer's local hour (RunsHeatmap colLabel getHours), so the story does too
  const hh = String(new Date(at(9)).getHours()).padStart(2, '0')
  assert.equal(h.text, `Busiest hour ${hh}:00: 3 runs, 2 with a warning or a guard stop.`)
  const t = runsTabStory('topology', { runs })
  assert.equal(t.text, '4 root runs started 5 sub-agent runs; most delegated: 4 sub-agents.')
  assert.deepEqual(t.entity, { kind: 'run', id: id(3), tab: 'topology' })
  assert.equal(runsTabStory('topology', { runs: [{ run_id: id(4) }] }).text, '1 root run, no sub-agents.')
})

test('no runs, unreadable or a tab without its own story: null (the hub headline stays)', () => {
  assert.equal(runsTabStory('list', { runs: [] }), null)
  assert.equal(runsTabStory('heatmap', null), null)
  assert.equal(runsTabStory('lineage', { runs }), null)
  for (const t of ['list', 'heatmap', 'topology', 'lineage', 'traces', 'explore']) assert.ok(RUNS_TAB_ACTION[t], t)
})

test('the Runs hub pages build no entity link by hand, and the hub tells its story with Why/Do', () => {
  for (const f of ['pages/Runs.jsx', 'pages/RunsHeatmap.jsx', 'pages/Topology.jsx', 'pages/Lineage.jsx', 'pages/hubs/RunsHub.jsx', 'components/run/RunsStory.jsx']) {
    const c = checkSource(f, readFileSync(new URL(`../${f}`, import.meta.url), 'utf8'))
    assert.deepEqual(c.violations.filter((v) => v.rule === 'hand-link'), [], f)
  }
  const s = checkSource('components/run/RunsStory.jsx', readFileSync(new URL('../components/run/RunsStory.jsx', import.meta.url), 'utf8'))
  assert.ok(s.story && s.whyDo && s.entityLink)
})
