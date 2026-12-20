import { test } from 'node:test'
import assert from 'node:assert/strict'
import { spendScopeNote, workspaceLabel, MAX_NAME } from './spendScope.js'

test('local single-user mode: no note', () => {
  assert.equal(spendScopeNote('local', { name: 'Team A' }), '')
  assert.equal(spendScopeNote(undefined, { name: 'Team A' }), '')
  assert.equal(spendScopeNote(null, null), '')
})

test('shared mode names the selected workspace', () => {
  assert.equal(spendScopeNote('shared', { id: 'w1', name: 'Team A' }), 'Spend shown for the selected workspace: Team A')
})

test('unknown name falls back to the generic wording (never the raw id)', () => {
  for (const ws of [null, undefined, {}, { id: 'w1' }, { id: 'w1', name: '   ' }]) {
    assert.equal(spendScopeNote('shared', ws), 'Spend shown for the selected workspace')
  }
})

test('long names are truncated with an ellipsis', () => {
  const long = 'x'.repeat(100)
  const n = spendScopeNote('shared', { name: long })
  assert.equal(workspaceLabel({ name: long }).length, MAX_NAME)
  assert.ok(workspaceLabel({ name: long }).endsWith('…'))
  assert.equal(n, `Spend shown for the selected workspace: ${'x'.repeat(MAX_NAME - 1)}…`)
  assert.equal(workspaceLabel({ name: 'x'.repeat(MAX_NAME) }), 'x'.repeat(MAX_NAME))
})

test('the org flag (for the later org toggle) names the organisation', () => {
  assert.equal(spendScopeNote('shared', { name: 'Team A' }, { org: true }), 'Spend shown for the whole organisation')
  assert.equal(spendScopeNote('local', null, { org: true }), '')
})
