import test from 'node:test'
import assert from 'node:assert/strict'
import { mergePeople, resetControl, roleChoices, roleControl, activeControl, groupActions, nodeRows, credentialRows, matrixModel, errorText } from './accessView.js'

const users = [
  { username: 'ann', role: 'admin', active: true, last_login: '2026-11-01' },
  { username: 'bob', role: 'viewer', active: false, last_login: null },
]
const principals = [
  { id: 'ann', display_name: 'Ann A', kind: 'user', status: 'active' },
  { id: 'sso1', display_name: 'Sam SSO', kind: 'user', status: 'active' },
]

test('mergePeople: local accounts and SSO-made people, one row each', () => {
  const rows = mergePeople(users, principals)
  assert.deepEqual(rows.map(r => r.id), ['ann', 'bob', 'sso1'])
  const ann = rows[0]
  assert.equal(ann.name, 'Ann A'); assert.equal(ann.local, true); assert.equal(ann.role, 'admin'); assert.equal(ann.status, 'active')
  assert.equal(rows[1].status, 'disabled'); assert.equal(rows[1].name, 'bob')
  assert.equal(rows[2].local, false); assert.equal(rows[2].role, ''); assert.equal(rows[2].status, 'active')
})

test('roleChoices: the registry roles, else the fixed set; never pusher', () => {
  assert.deepEqual(roleChoices({ roles: [{ role: 'admin' }, { role: 'viewer' }, { role: 'pusher' }] }), ['admin', 'viewer'])
  assert.deepEqual(roleChoices(null), ['admin', 'operator', 'viewer', 'custodian'])
})

test('roleControl: last active admin keeps the role; managed and non-local are read-only', () => {
  const rows = mergePeople(users, principals)
  assert.match(roleControl(rows[0], rows).reason, /last active admin/)
  assert.equal(roleControl(rows[1], rows).disabled, false)
  assert.match(roleControl(rows[2], rows).reason, /identity provider/i)
  const managed = { ...rows[1], managed: true }
  assert.match(roleControl(managed, rows).reason, /Managed by IdP/)
  const two = [...rows, { id: 'cy', local: true, role: 'admin', status: 'active' }]
  assert.equal(roleControl(two[0], two).disabled, false)
})

test('activeControl: deactivate blocked for last admin, reactivate fine', () => {
  const rows = mergePeople(users, principals)
  assert.equal(activeControl(rows[0], rows).disabled, true)
  assert.equal(activeControl(rows[0], rows).label, 'Deactivate')
  assert.equal(activeControl(rows[1], rows).label, 'Reactivate'); assert.equal(activeControl(rows[1], rows).disabled, false)
  assert.equal(activeControl(rows[1], rows).next, true)
  assert.equal(activeControl(rows[2], rows).disabled, true)
})

const defs = [{ id: 'config', kind: 'dashboard', summary: 'Change settings' }, { id: 'node.read', kind: 'namespace', summary: 'Read' },
  { id: 'node.write', kind: 'namespace', summary: 'Write' }]

test('groupActions: by resource kind, unknown ids under Other', () => {
  assert.deepEqual(groupActions(['node.write', 'config', 'node.read', 'zzz'], defs),
    [{ group: 'Dashboard', ids: ['config'] }, { group: 'Namespace', ids: ['node.read', 'node.write'] }, { group: 'Other', ids: ['zzz'] }])
  assert.deepEqual(groupActions([], defs), [])
})

test('nodeRows: source text, capped note, via list', () => {
  const rows = nodeRows([{ kind: 'namespace', id: 'n1', name: 'Sales', parent: 'c1', role: 'viewer', source: 'group:finance',
    via: [{ role: 'viewer', source: 'group:finance' }, { role: 'operator', source: 'manual' }], actions: ['node.read'], capped: true }], defs)
  assert.equal(rows[0].name, 'Sales'); assert.equal(rows[0].source, 'via group finance')
  assert.match(rows[0].cappedNote, /capped/i); assert.equal(rows[0].via.length, 2)
  assert.deepEqual(rows[0].groups, [{ group: 'Namespace', ids: ['node.read'] }])
  const plain = nodeRows([{ id: 'x', role: 'viewer', source: 'manual', actions: [] }], defs)[0]
  assert.equal(plain.source, 'assigned directly'); assert.equal(plain.cappedNote, '')
})

test('credentialRows: whitelisted columns only, expiry and status text; no secret ever', () => {
  const now = Date.parse('2026-11-18T00:00:00Z')
  const rows = credentialRows([{ kind: 'api_key', id: 'k1', label: 'ci', owner: 'ann', scope: 'ws_a', expires_at: null, last_used_at: null,
    status: 'active', secret: 'sk-leak', token: 'ccwt_leak', hash: 'h' },
  { kind: 'device_login', id: 'd1', label: '', owner: 'ann', scope: '', expires_at: '2026-11-01T00:00:00Z', last_used_at: '2026-10-30T00:00:00Z', status: 'expired' }], now)
  assert.equal(rows[0].kindLabel, 'API key'); assert.equal(rows[0].expires, 'Never'); assert.equal(rows[0].lastUsed, 'Never used')
  assert.equal(rows[1].label, 'd1'); assert.equal(rows[1].expires, 'Expired 2026-11-01'); assert.equal(rows[1].kindLabel, 'Device login')
  assert.doesNotMatch(JSON.stringify(rows), /leak|"hash"/)
})

test('matrixModel: roles as columns, actions grouped by kind with summaries and delegated flag', () => {
  const m = matrixModel({ roles: [{ role: 'admin', ceiling: 'all', permissions: ['config', 'node.read'] }, { role: 'viewer', ceiling: 'read', permissions: ['node.read'] }],
    actions: defs, delegated_roles: ['operator'], delegated_actions: [{ id: 'node.write', roles: ['operator'], write: true, summary: 'Write in delegated scope' }] })
  assert.deepEqual(m.roles.map(r => r.role), ['admin', 'viewer'])
  const dash = m.groups.find(g => g.group === 'Dashboard')
  assert.equal(dash.rows[0].cells.admin, true); assert.equal(dash.rows[0].cells.viewer, false)
  assert.equal(m.groups.find(g => g.group === 'Namespace').rows.length, 2)
  assert.equal(m.delegated.length, 1); assert.deepEqual(m.delegatedRoles, ['operator'])
  assert.deepEqual(matrixModel(null), { roles: [], groups: [], delegated: [], delegatedRoles: [] })
})

test('errorText: the backend message, else a fallback', () => {
  assert.equal(errorText(new Error('the last active admin cannot be disabled')), 'the last active admin cannot be disabled')
  assert.equal(errorText(null), 'The change failed')
})

test('mergePeople: the server decides managed (list flag, principal org_role) and the mapped role shows', () => {
  const us = [{ username: 'ann', role: 'viewer', active: true, org_role_managed: true }, { username: 'bob', role: 'viewer', active: true, org_role_managed: false }]
  const ps = [{ id: 'ann', display_name: 'Ann', kind: 'user', org_role: { role: 'operator', managed: true } },
    { id: 'bob', display_name: 'Bob', kind: 'user', org_role: { role: 'viewer', managed: false } },
    { id: 'sso1', display_name: 'Sam', kind: 'user', org_role: { role: 'operator', managed: true } }]
  const rows = mergePeople(us, ps)
  assert.equal(rows[0].managed, true); assert.equal(rows[0].role, 'operator')
  assert.equal(rows[1].managed, false); assert.equal(rows[1].role, 'viewer')
  assert.equal(rows[2].local, false); assert.equal(rows[2].managed, true); assert.equal(rows[2].role, 'operator')
  assert.match(roleControl(rows[0], rows).reason, /Managed by IdP/)
  // the list flag alone is enough when the principal has no org_role (local mode)
  assert.equal(mergePeople(us, [])[0].managed, true)
})

test('resetControl: only an admin, only a local unmanaged account', () => {
  const local = { id: 'a', local: true, managed: false }
  assert.equal(resetControl(local, true).visible, true)
  assert.equal(resetControl(local, true).label, 'Reset password')
  assert.equal(resetControl(local, false).visible, false)
  assert.equal(resetControl({ ...local, managed: true }, true).visible, false)
  assert.equal(resetControl({ ...local, local: false }, true).visible, false)
})

test('matrixModel groups use the registry kind as served (lowercase dashboard / namespace)', () => {
  const m = matrixModel({ roles: [{ role: 'admin', permissions: ['config'] }], actions: [{ id: 'config', kind: 'dashboard' }, { id: 'node.read', kind: 'namespace' }] })
  assert.deepEqual(m.groups.map(g => g.group), ['Dashboard', 'Namespace'])
})
