import test from 'node:test'
import assert from 'node:assert/strict'
import { sessionRows, sessionLabel, unrecordedNote, runMatches, shortId } from './scopeSearch.js'

const S = [
  { session_id: 'a1b2c3d4-0000-4000-8000-000000000001', runs: 2, run_family: 5, started_at: '2026-11-01T10:00:00Z', last_active: '2026-11-01T12:00:00Z', client: 'claude-code', title: 'fix login', tokens_saved: 4000 },
  { session_id: 'sess-2', runs: 1, run_family: 1, client: '', title: '', tokens_saved: 0 },
  { runs: 9 },
]
test('session rows: label, subagent count, tokens; rows without an id are dropped', () => {
  const rows = sessionRows({ sessions: S })
  assert.equal(rows.length, 2)
  assert.deepEqual([rows[0].label, rows[0].short, rows[0].subagents, rows[0].tokens, rows[0].client], ['fix login', 'a1b2c3d4', 3, 4000, 'claude-code'])
  assert.equal(rows[1].label, 'sess-2'); assert.equal(rows[1].subagents, 0)
  assert.deepEqual(sessionRows(null), [])
  assert.equal(sessionLabel({ session_id: 'abcdefghijkl', title: '  ' }), shortId('abcdefghijkl'))
})
test('unrecorded note states counts, and is empty when every run has a session', () => {
  assert.match(unrecordedNote({ runs_without_session: 3, runs_total: 10 }), /3 of 10 runs have no Session ID recorded/)
  assert.equal(unrecordedNote({ runs_without_session: 0, runs_total: 10 }), '')
  assert.equal(unrecordedNote(null), '')
})
test('run search matches id, title and client, case-insensitively, and caps the list', () => {
  const runs = Array.from({ length: 30 }, (_, i) => ({ run_id: `id-${i}`, title: i % 2 ? 'Refactor' : 'Other', client: 'codex' }))
  assert.equal(runMatches(runs, '').length, 20)
  assert.equal(runMatches(runs, 'REFACT', 100).length, 15)
  assert.equal(runMatches(runs, 'id-7')[0].run_id, 'id-7')
  assert.equal(runMatches(runs, 'nope').length, 0)
  assert.deepEqual(runMatches(null, 'x'), [])
})
