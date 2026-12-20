import test from 'node:test'
import assert from 'node:assert/strict'
import {
  WS_ROLES, LAST_ADMIN_REASON, refusalText, normRole, roleControl, removeControl, transferTargets, stepsDown,
  deleteControl, confirmMatches,
} from './workspaceRoles.js'

const opts = (admin, operator, viewer = true) => [
  { role: 'admin', allowed: admin, ...(admin ? {} : { reason: 'above_org_role' }) },
  { role: 'operator', allowed: operator, ...(operator ? {} : { reason: 'above_org_role' }) },
  { role: 'viewer', allowed: viewer },
]

test('the role set is fixed, strongest first, and the legacy user is operator', () => {
  assert.deepEqual(WS_ROLES, ['admin', 'operator', 'viewer'])
  assert.equal(normRole('user'), 'operator')
  assert.equal(normRole('viewer'), 'viewer')
})

test('an option the org role caps is disabled with the cap as the reason', () => {
  const m = { principal_id: 'bob', ws_role: 'operator', org_role: 'operator', cap: 'operator', options: opts(false, true) }
  const c = roleControl(m, true)
  assert.equal(c.kind, 'select')
  assert.deepEqual(c.options.map(o => [o.value, o.disabled]), [['admin', true], ['operator', false], ['viewer', false]])
  assert.match(c.options[0].reason, /organization role operator.*at most operator/)
  assert.equal(c.note, '')
})

test('a stored role above the cap is explained', () => {
  const m = { principal_id: 'c', ws_role: 'admin', capped: true, effective_role: 'viewer', cap: 'viewer', org_role: 'viewer', options: opts(false, false) }
  const c = roleControl(m, true)
  assert.match(c.note, /Stored admin, in effect viewer/)
  assert.ok(c.options[0].disabled && c.options[1].disabled && !c.options[2].disabled)
})

test('the last workspace admin is locked with a reason; a group row and a non-manager are read-only', () => {
  const last = { principal_id: 'a', ws_role: 'admin', locked: 'last_workspace_admin', options: opts(true, true) }
  const c = roleControl(last, true)
  assert.equal(c.kind, 'locked'); assert.equal(c.disabled, true); assert.equal(c.reason, LAST_ADMIN_REASON)
  assert.deepEqual(removeControl(last), { disabled: true, reason: LAST_ADMIN_REASON })
  assert.deepEqual(removeControl({ principal_id: 'b' }), { disabled: false, reason: '' })
  const viaGroup = { principal_id: 'b', ws_role: 'user', via: 'grp_x' }
  assert.equal(roleControl(viaGroup, true).kind, 'text')
  assert.equal(roleControl(viaGroup, true).value, 'operator')
  assert.equal(removeControl(viaGroup).disabled, true)
  assert.equal(roleControl({ principal_id: 'b', ws_role: 'admin' }, false).kind, 'text')
})

test('without server options every role is offered (an older server)', () => {
  const c = roleControl({ principal_id: 'x', ws_role: 'viewer' }, true)
  assert.ok(c.options.every(o => !o.disabled))
})

test('transfer targets: not yourself, not via a group, capped people listed disabled with the reason', () => {
  const members = [
    { principal_id: 'me', display_name: 'Me', kind: 'user', ws_role: 'admin', options: opts(true, true) },
    { principal_id: 'dave', display_name: 'Dave', kind: 'user', ws_role: 'operator', options: opts(true, true) },
    { principal_id: 'bob', display_name: 'Bob', kind: 'user', ws_role: 'operator', org_role: 'operator', cap: 'operator', options: opts(false, true) },
    { principal_id: 'g', display_name: 'Via', kind: 'user', via: 'grp_x', ws_role: 'operator' },
  ]
  const t = transferTargets(members, 'me')
  assert.deepEqual(t.map(x => [x.value, x.disabled]), [['dave', false], ['bob', true]])
  assert.match(t[1].reason, /at most operator/)
  assert.equal(stepsDown(members, 'me'), true)
  assert.equal(stepsDown(members, 'root'), false)
})

test('delete: only an archived workspace, never the default one, and the exact name', () => {
  assert.equal(deleteControl(null).visible, false)
  assert.match(deleteControl({ id: 'ws_a', name: 'A', status: 'active' }).reason, /Archive the workspace first/)
  assert.equal(deleteControl({ id: 'ws_default', name: 'Default', status: 'archived' }).disabled, true)
  assert.deepEqual(deleteControl({ id: 'ws_a', name: 'A', status: 'archived' }), { visible: true, disabled: false, reason: '' })
  const w = { id: 'ws_a', name: 'Finance Team', status: 'archived' }
  assert.equal(confirmMatches(w, 'Finance Team'), true)
  assert.equal(confirmMatches(w, 'finance team'), false)
  assert.equal(confirmMatches(w, 'Finance Team '), false)
  assert.equal(confirmMatches(w, ''), false)
})

test('server refusals read as sentences, an unknown code stays as is', () => {
  assert.match(refusalText('above_org_role'), /organization role/)
  assert.match(refusalText('has_applications'), /applications/)
  assert.equal(refusalText('something_new'), 'something_new')
})
