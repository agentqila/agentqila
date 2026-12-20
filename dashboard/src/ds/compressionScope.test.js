import test from 'node:test'
import assert from 'node:assert/strict'
import { scopedView, runsCapNote, scopeMissText, RUNS_LISTED } from './compressionView.js'

test('scopedView: totals, stages, agents and the runs behind the figures come straight from the answer', () => {
  const v = scopedView({
    compression: { tokens_saved: 450, tokens_added: 2, usd_saved: 0.45, pct_of_input: 18.4, approx_requests: 0 },
    graph: { nodes: [{ id: 'log_collapse', label: 'Log collapse', ran: 3, acted: 2, tokens_saved: 350, usd_saved: 0.3, state: 'ran' }] },
    by_agent: [{ agent_id: 'agent-a', requests: 2, tokens_saved: 350, usd_saved: 0.3 }],
    runs: [{ run_id: 'r1', title: 'first', client: 'claude-code', subagents: 1, tokens_saved: 400, usd_saved: 0.4 }, { run_id: 'r2', tokens_saved: 50 }],
    run_count: 2, runs_total: 2, without_session: 0,
  })
  assert.equal(v.totals.tokens, 450); assert.equal(v.totals.pct, 18.4)
  assert.equal(v.rows.find((r) => r.id === 'log_collapse').tokens, 350)
  assert.equal(v.agents[0].agent, 'agent-a')
  assert.deepEqual(v.runs.map((r) => [r.id, r.to, r.bar]), [['r1', '/runs/r1', 100], ['r2', '/runs/r2', 13]])
  assert.equal(v.total, 2)
})
test('scopedView of nothing is empty, never invented', () => {
  const v = scopedView(null)
  assert.equal(v.totals.tokens, 0); assert.deepEqual(v.runs, []); assert.equal(v.total, 0)
})
test('runsCapNote states the counts; the cap is 50', () => {
  assert.equal(RUNS_LISTED, 50)
  assert.match(runsCapNote(50, 80), /Showing the 50 runs with the most tokens saved of 80/)
  assert.match(runsCapNote(3, 3), /All 3 runs/)
  assert.match(runsCapNote(1, 1), /All 1 run behind/)
  assert.equal(runsCapNote(0, 0), '')
})
test('scopeMissText separates not-found from a failure', () => {
  assert.match(scopeMissText('session', 'run or session not found'), /No Session ID with this id was found/)
  assert.match(scopeMissText('run', 'HTTP 500'), /Could not load compression for this run: HTTP 500/)
})
