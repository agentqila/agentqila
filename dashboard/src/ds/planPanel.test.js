import test from 'node:test'
import assert from 'node:assert/strict'
import { planLine, planClause, divergenceText, panelRows, MATCH_HINT, NOT_RECORDED_TEXT } from './planPanel.js'

const body = {
  recorded: true, metrics: { replans: 2, proposed_plans: 0 },
  snapshots: [{ kind: 'todo', items: 3, completed: 0, in_progress: 1 }, { kind: 'todo', items: 5, completed: 2, in_progress: 1 }],
}

test('plan line: items, done, in progress, re-planned', () => {
  assert.equal(planLine(body), '5 items · 2 done · 1 in progress · re-planned 2×')
})

test('zero parts are left out', () => {
  assert.equal(planLine({ recorded: true, metrics: { replans: 0 }, snapshots: [{ kind: 'todo', items: 1, completed: 0, in_progress: 0 }] }),
    '1 item · 0 done')
})

test('not recorded is not "no plan"', () => {
  assert.equal(planLine({ recorded: false }), 'plan not recorded for this run')
  assert.equal(NOT_RECORDED_TEXT, 'plan not recorded for this run')
  assert.doesNotMatch(planLine({ recorded: false }), /no plan/i)
})

test('position-matching hint', () => { assert.match(MATCH_HINT, /matched by position/) })

test('a proposed plan only is counted as proposed, with no progress claim', () => {
  const b = { recorded: true, metrics: { proposed_plans: 1, replans: 0 }, snapshots: [{ kind: 'proposed', items: 4 }] }
  assert.equal(planLine(b), '1 proposed plan')
  assert.equal(planClause(b), '')
})

test('findings and rows', () => {
  assert.equal(divergenceText({ code: 'stuck', detail: '4 snapshots' }), 'stuck on one item: 4 snapshots')
  const p = { ...body, run_id: 'r', parent_run_id: null, divergence: [{ code: 'abandoned', detail: '2 of 5 done' }],
    agents: [{ run_id: 'c', parent_run_id: 'r', recorded: false }, { ...body, run_id: 'd', parent_run_id: 'r', label: 'Explore' }] }
  const rows = panelRows(p)
  assert.equal(rows.rows.length, 2)
  assert.equal(rows.unrecorded, 1)
  assert.equal(rows.rows[0].label, 'main')
  assert.equal(rows.rows[1].label, 'Explore')
  assert.deepEqual(rows.rows[0].findings, ['plan abandoned: 2 of 5 done'])
})
