import test from 'node:test'
import assert from 'node:assert/strict'
import { projectRows, projectDetail, canEdit, canCreate, nameError, createBody, memberChoices, catalogChoices, errorWords, NAME_MAX } from './projectsView.js'

test('rows put team projects first, then personal ones, each by name; junk rows are dropped', () => {
  const r = projectRows({ projects: [
    { id: 'prj_1', name: 'zeta', kind: 'team' }, { id: 'prj_2', name: 'me', kind: 'personal' }, { id: 'prj_3', name: 'alpha', kind: 'team' }, null, { name: 'no id' }] })
  assert.deepEqual(r.map(p => p.id), ['prj_3', 'prj_1', 'prj_2'])
  assert.equal(r[2].word, 'Personal project')
  assert.deepEqual(projectRows({ error: 'x' }), [])
})

test('the detail needs an id and keeps members, catalogs and the run count', () => {
  assert.equal(projectDetail({ name: 'x' }), null)
  const d = projectDetail({ id: 'prj_1', name: 'A', kind: 'team', members: ['ann'], catalogs: ['cat_1'], runs: 4, status: 'archived' })
  assert.deepEqual([d.members, d.catalogs, d.runs, d.archived], [['ann'], ['cat_1'], 4, true])
  assert.equal(projectDetail({ id: 'prj_1' }).runs, null)
})

test('only workspace admins and org admins edit, and never a personal project', () => {
  const team = { kind: 'team' }; const personal = { kind: 'personal' }
  assert.equal(canEdit({ myRole: 'admin' }, team), true)
  assert.equal(canEdit({ orgRole: 'admin' }, team), true)
  assert.equal(canEdit({ myRole: 'user', orgRole: 'viewer' }, team), false)
  assert.equal(canEdit({ myRole: 'admin' }, personal), false)
  assert.equal(canEdit({ myRole: 'admin' }, null), false)
  assert.equal(canCreate({ myRole: 'user' }), false)
  assert.equal(canCreate({ orgRole: 'admin' }), true)
})

test('names are checked before the call and the body is trimmed', () => {
  assert.equal(nameError('  '), 'Enter a name')
  assert.match(nameError('x'.repeat(NAME_MAX + 1)), /At most 128/)
  assert.equal(nameError('Data team'), null)
  assert.deepEqual(createBody({ name: ' Data ', members: ['ann'], catalogs: undefined }), { name: 'Data', members: ['ann'], catalogs: [] })
})

test('choices leave out what the project already has', () => {
  const p = { members: ['ann'], catalogs: ['cat_a'] }
  const m = memberChoices([{ principal_id: 'ann' }, { principal_id: 'bob', display_name: 'Bob' }, { principal_id: 'bob' }, { principal_id: 'grp_x', kind: 'group' }, { principal_id: 'bad id' }], p)
  assert.deepEqual(m.map(o => o.value), ['bob', 'grp_x'])
  assert.equal(m[1].label, 'grp_x (group)')
  assert.deepEqual(catalogChoices([{ catalog: 'cat_a', name: 'A' }, { catalog: 'cat_b', name: 'B' }], p), [{ value: 'cat_b', label: 'B' }])
})

test('the server codes are put in words', () => {
  assert.match(errorWords(new Error('name_taken')), /exists/)
  assert.equal(errorWords(new Error('boom')), 'boom')
  assert.match(errorWords(null), /did not accept/)
})
