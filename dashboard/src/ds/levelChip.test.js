import test from 'node:test'
import assert from 'node:assert/strict'
import { levelChipLabel, levelOfRow, levelSortText } from './levelChip.js'
import { SCOPES } from './adminLayout.js'

const levels = {
  users: { alice: { level: 'organization', label: 'Organization', detail: '' }, bob: { level: 'department', label: 'Department', detail: 'Finance' } },
  groups: { g1: { level: 'workspace', label: 'Workspace', detail: 'A, B' } },
}

test('the chip says the console\'s own words, including Department', () => {
  assert.equal(SCOPES.department, 'Department')
  assert.equal(levelChipLabel('department'), 'Department')
  assert.equal(levelChipLabel('personal'), 'Personal')
  assert.equal(levelChipLabel('nonsense'), 'nonsense')
})

test('a row with no answer draws no chip and sorts as empty; never a guessed level', () => {
  assert.deepEqual(levelOfRow(levels, 'users', 'bob'), { key: 'department', label: 'Department', detail: 'Finance' })
  assert.equal(levelOfRow(levels, 'users', 'nobody'), null)
  assert.equal(levelOfRow(null, 'users', 'bob'), null)
  assert.equal(levelSortText(levels, 'users', 'bob'), 'Department: Finance')
  assert.equal(levelSortText(levels, 'users', 'alice'), 'Organization')
  assert.equal(levelSortText(levels, 'groups', 'g1'), 'Workspace: A, B')
  assert.equal(levelSortText(levels, 'groups', 'zzz'), '')
})
