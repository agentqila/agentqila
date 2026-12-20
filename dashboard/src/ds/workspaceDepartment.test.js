// Department visibility for workspaces: helpers, the create form's Department select, breadcrumbs in local and shared mode.
import test from 'node:test'
import assert from 'node:assert/strict'
import { workspaceWithDepartment, departmentOptionsFor, defaultDepartmentId } from './workspaceDepartment.js'
import { breadcrumbs } from '../shell.js'
import { renderEntry, P } from './ssrHarness.js'

const deps = [
  { id: 'd_fin', name: 'Finance', status: 'active', is_default: false },
  { id: 'd_old', name: 'Archive', status: 'archived', is_default: false },
  { id: 'd_gen', name: 'General', status: 'active', is_default: true },
]

test('workspace · department label; unknown department leaves the workspace alone', () => {
  assert.equal(workspaceWithDepartment({ name: 'Alpha', department_name: 'General' }), 'Alpha · General')
  assert.equal(workspaceWithDepartment({ id: 'ws_a' }), 'ws_a')
  assert.equal(workspaceWithDepartment(null), '')
})

test('department options: active only, default first and labelled; the form starts on the default', () => {
  assert.deepEqual(departmentOptionsFor(deps), [{ value: 'd_gen', label: 'General (default)' }, { value: 'd_fin', label: 'Finance' }])
  assert.equal(defaultDepartmentId(deps), 'd_gen')
  assert.equal(defaultDepartmentId([deps[0]]), 'd_fin', 'no default among the active ones: the first active')
  assert.equal(defaultDepartmentId([]), ''); assert.equal(defaultDepartmentId(null), '')
})

test('create-workspace form has a required Department select before the bindings; the body carries department_id', async () => {
  const out = await renderEntry(`import { workspaceFields, workspaceBody } from ${P('pages', 'account', 'Workspaces.jsx')}
const deps = ${JSON.stringify(deps)}
const fields = workspaceFields([], [], [], deps)
console.log('@@' + JSON.stringify({ fields: fields.map(f => ({ name: f.name, type: f.type, required: f.required, default: f.default, options: f.options })),
  body: workspaceBody({ name: ' Alpha ', description: '', department_id: 'd_fin', runs_schema_id: 'n1' }), bare: workspaceBody({ name: 'B' }) }))`)
  const names = out.fields.map(f => f.name)
  const dep = out.fields[names.indexOf('department_id')]
  assert.equal(dep.type, 'select'); assert.equal(dep.required, true); assert.equal(dep.default, 'd_gen')
  assert.deepEqual(dep.options.map(o => o.value), ['d_gen', 'd_fin'])
  assert.ok(names.indexOf('department_id') < names.indexOf('rw'))
  assert.equal(out.body.department_id, 'd_fin'); assert.equal(out.body.name, 'Alpha')
  assert.equal('department_id' in out.bare, false, 'omitted when none is chosen: the server uses the default')
})

test('breadcrumbs name the department in local and shared mode', () => {
  const labels = (o) => breadcrumbs('/w/ws_a/runs', null, { workspaceName: 'Alpha', ...o }).map(c => c.label)
  assert.deepEqual(labels({ shared: true, departmentName: 'Finance' }).slice(0, 3), ['Organization', 'Finance', 'Alpha'])
  assert.deepEqual(labels({ shared: false, departmentName: 'General' }).slice(0, 2), ['General', 'Alpha'], 'a local install shows the department too')
  assert.deepEqual(labels({ shared: false })[0], 'Alpha', 'unknown department: nothing extra')
  const local = breadcrumbs('/w/ws_a/runs', null, { workspaceName: 'Alpha', departmentName: 'General', departmentTo: '' })[0]
  assert.equal(local.to, '', 'not linked for someone who may not open the Account console')
  assert.equal(breadcrumbs('/w/ws_a/runs', null, { workspaceName: 'Alpha', departmentName: 'General' })[0].to, '/account/departments')
})
