import test from 'node:test'
import assert from 'node:assert/strict'
import { roleOptionsFor, delegationRows, principalChoices, hasDelegation, delegatedAccountNav, visibleDepartments } from './delegationsView.js'

const OPTIONS = [
  { role: 'department_admin', label: 'Department admin', scope_kinds: ['department'] },
  { role: 'application_owner', label: 'Application owner', scope_kinds: ['application'] },
  { role: 'auditor', label: 'Auditor', scope_kinds: ['org', 'department'] },
]

test('role options come from the core options, filtered by scope kind', () => {
  assert.deepEqual(roleOptionsFor(OPTIONS, 'department').map(o => o.value), ['department_admin', 'auditor'])
  assert.deepEqual(roleOptionsFor(OPTIONS, 'org').map(o => o.value), ['auditor'])
  assert.deepEqual(roleOptionsFor(null, 'org'), [])
})

test('rows show who, role, scope and who appointed when; revoked rows are left out', () => {
  const rows = delegationRows([
    { delegation_id: 'd1', principal_id: 'alice', role: 'department_admin', scope_kind: 'department', scope_id: 'dep_1',
      created_by: 'root', created_by_role: 'org_admin', created_at: '2026-11-15T10:00:00+00:00' },
    { delegation_id: 'd2', principal_id: 'bob', role: 'auditor', scope_kind: 'org', scope_id: 'org_default', revoked_at: 'x' },
  ], OPTIONS, [{ id: 'alice', name: 'Alice' }])
  assert.deepEqual(rows, [{ id: 'd1', who: 'Alice', principal: 'alice', role: 'Department admin', scope: 'department dep_1',
    appointedBy: 'root (org admin)', appointedAt: '2026-11-15' }])
})

test('principal choices drop those already holding the role', () => {
  const got = principalChoices([{ id: 'a', name: 'A' }, { id: 'b' }], [{ principal_id: 'a', role: 'auditor' }], 'auditor')
  assert.deepEqual(got, [{ value: 'b', label: 'b' }])
})

test('a department admin sees only the Departments page; org admins everything; others nothing', () => {
  const nav = [{ section: 'Ownership', items: [{ to: '/account/departments' }, { to: '/account/workspaces' }] },
    { section: 'Data', items: [{ to: '/account/catalogs' }] }]
  const scopes = { department_admin: ['dep_1'], application_owner: [], auditor: { org: false, departments: [] } }
  assert.deepEqual(delegatedAccountNav(nav, scopes, false), [{ section: 'Ownership', items: [{ to: '/account/departments' }] },
    { section: 'Monitor', items: [{ to: '/account/departments/dep_1/monitor', label: 'dep_1 monitor', icon: 'MO' }] }])  // E2
  assert.equal(delegatedAccountNav(nav, scopes, true), nav)
  assert.deepEqual(delegatedAccountNav(nav, { department_admin: [], auditor: { org: false } }, false), [])
  assert.ok(hasDelegation({ auditor: { org: true } }) && !hasDelegation(null))
  assert.deepEqual(visibleDepartments([{ id: 'dep_1' }, { id: 'dep_2' }], scopes, false), [{ id: 'dep_1' }])
})

test('E2: a department admin gets a Monitor entry per administered department and a Monitor tab', async () => {
  const { departmentMonitorLinks, departmentTabs, pickDepartmentTab } = await import('./delegationsView.js')
  const nav = [{ section: 'Ownership', items: [{ to: '/account/departments' }, { to: '/account/workspaces' }] }]
  const scopes = { department_admin: ['dep 1'], auditor: { org: false, departments: ['dep_2'] },
    departments: [{ id: 'dep 1', name: 'Finance' }, { id: 'dep_2', name: 'Support' }] }
  assert.deepEqual(delegatedAccountNav(nav, scopes, false), [
    { section: 'Ownership', items: [{ to: '/account/departments' }] },
    { section: 'Monitor', items: [{ to: '/account/departments/dep%201/monitor', label: 'Finance monitor', icon: 'MO' }] },
  ])
  assert.deepEqual(departmentMonitorLinks({ auditor: { org: true } }), [])  // an auditor alone: no admin monitor
  assert.deepEqual(departmentTabs(scopes).map(t => t.id), ['admins', 'monitor'])
  assert.deepEqual(departmentTabs({ department_admin: [] }).map(t => t.id), ['admins'])
  assert.equal(pickDepartmentTab(departmentTabs(scopes), 'monitor'), 'monitor')
  assert.equal(pickDepartmentTab(departmentTabs({}), 'monitor'), 'admins')
})

test('E1b: an auditor also sees the Audit page in the delegated sidebar', () => {
  const nav = [{ section: 'Operate', items: [{ to: '/account/audit' }, { to: '/account/tokens' }] }]
  assert.deepEqual(delegatedAccountNav(nav, { department_admin: [], auditor: { org: false, departments: ['d'] } }, false),
    [{ section: 'Operate', items: [{ to: '/account/audit' }] }])
  assert.deepEqual(delegatedAccountNav(nav, { department_admin: ['d'], auditor: { org: false, departments: [] } }, false).length, 1)
})

test('department and workspace admins reach Organization tree, Compliance frameworks and Get started', async () => {
  const { administers, administersScope, delegatedHome } = await import('./delegationsView.js')
  const nav = [{ section: 'Ownership', items: [{ to: '/account/departments' }, { to: '/account/organization' }] },
    { section: 'Security', items: [{ to: '/account/compliance-frameworks' }, { to: '/account/get-started' }, { to: '/account/tokens' }] }]
  const dept = { department_admin: ['d'], workspace_admin: [], auditor: { org: false, departments: [] } }
  const paths = n => n.flatMap(s => s.items.map(i => i.to))
  assert.deepEqual(paths(delegatedAccountNav(nav, dept, false)), ['/account/departments', '/account/organization', '/account/compliance-frameworks', '/account/get-started', '/account/departments/d/monitor'])
  // a workspace admin alone holds no delegation: no Departments page, but the tree, Compliance and Get started
  const wsa = { department_admin: [], workspace_admin: ['w'], auditor: { org: false, departments: [] } }
  assert.ok(administers(wsa) && administersScope(wsa) && !hasDelegation(wsa))
  assert.deepEqual(paths(delegatedAccountNav(nav, wsa, false)), ['/account/organization', '/account/compliance-frameworks', '/account/get-started'])
  assert.equal(delegatedHome(wsa), '/account/organization')
  assert.equal(delegatedHome(dept), '/account/departments')
  // an auditor reads: Departments and the tree, no Compliance (the server refuses it) and no Get started
  const aud = { department_admin: [], workspace_admin: [], auditor: { org: true, departments: [] } }
  assert.ok(!administersScope(aud))
  assert.deepEqual(paths(delegatedAccountNav(nav, aud, false)), ['/account/departments', '/account/organization'])
  assert.deepEqual(delegatedAccountNav(nav, { department_admin: [], workspace_admin: [], auditor: { org: false } }, false), [])
})
