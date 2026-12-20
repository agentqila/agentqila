import test from 'node:test'
import assert from 'node:assert/strict'
import { ALL_DEPARTMENTS, departmentOptions, departmentOf, workspacesIn } from './departmentScope.js'

const wss = [
  { id: 'ws_a', name: 'Alpha', department_id: 'dep_t', department_name: 'Treasury' },
  { id: 'ws_b', name: 'Beta', department_id: 'dep_g', department_name: 'General' },
  { id: 'ws_c', name: 'Gamma', department_id: 'dep_t', department_name: 'Treasury' },
  { id: 'ws_d', name: 'Delta' },
]

test('department step: options only from the stored mapping, by name, with counts', () => {
  assert.deepEqual(departmentOptions(wss), [{ id: 'dep_g', name: 'General', count: 1 }, { id: 'dep_t', name: 'Treasury', count: 2 }])
  assert.deepEqual(departmentOptions([{ id: 'ws_default', name: 'Default', ws_role: 'admin' }]), [], 'local mode: nothing new')
  assert.deepEqual(departmentOptions(null), [])
})

test('department step: filter and preselect', () => {
  assert.deepEqual(workspacesIn(wss, 'dep_t').map(w => w.id), ['ws_a', 'ws_c'])
  assert.equal(workspacesIn(wss, ALL_DEPARTMENTS).length, 4)
  assert.equal(departmentOf(wss, 'ws_b'), 'dep_g')
  assert.equal(departmentOf(wss, 'ws_d'), ALL_DEPARTMENTS)
})
