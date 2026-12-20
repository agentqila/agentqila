import test from 'node:test'
import assert from 'node:assert/strict'
import {
  actionGroups, assignBody, assignProblem, assignableRoles, assignmentRows, builtinRows, draftProblem, emptyDraft,
  nodeOptions, reasonText, refusalText, roleBody, roleRows, setLevel, toggleAction,
} from './customRoles.js'

const ACTIONS = [
  { id: 'read', summary: 'See metrics', level: 'workspace', eligible: true },
  { id: 'config', summary: 'Change settings', level: 'org', eligible: true },
  { id: 'content', summary: 'Read stored content', level: 'org', eligible: false, reason: 'content_action' },
  { id: 'delegated.department.view', summary: 'See the department', level: 'department', eligible: true },
  { id: 'run.debug.list', summary: 'List held requests', level: 'namespace', eligible: true },
]

test('content actions are shown disabled with the reason, whatever the level', () => {
  const g = actionGroups(ACTIONS, 'org', ['content'])
  const row = g.flatMap(x => x.rows).find(r => r.id === 'content')
  assert.equal(row.disabled, true)
  assert.match(row.reason, /Stored content is never part of a custom role/)
  assert.equal(row.checked, true, 'a stale selection stays visible, but the row cannot be ticked')
})

test('actions above the chosen level are disabled; the groups follow the level they work at', () => {
  const g = actionGroups(ACTIONS, 'workspace', [])
  assert.deepEqual(g.map(x => x.level), ['org', 'department', 'workspace', 'namespace'])
  const by = id => g.flatMap(x => x.rows).find(r => r.id === id)
  assert.equal(by('read').disabled, false)
  assert.equal(by('config').disabled, true)
  assert.match(by('config').reason, /above the level/)
  assert.equal(by('run.debug.list').disabled, true)
  assert.equal(actionGroups(ACTIONS, 'namespace', []).flatMap(x => x.rows).find(r => r.id === 'run.debug.list').disabled, false)
})

test('toggle and level change keep the draft consistent', () => {
  let d = emptyDraft()
  d = toggleAction(d, 'read', true)
  d = toggleAction(d, 'config', true)
  d = toggleAction(d, 'config', true)
  assert.deepEqual(d.actions, ['read', 'config'])
  assert.deepEqual(setLevel(d, 'workspace', ACTIONS).actions, ['read'], 'an action above the new level is dropped')
  assert.deepEqual(toggleAction(d, 'read', false).actions, ['config'])
})

test('the draft says what is missing and builds the body', () => {
  const d = emptyDraft()
  assert.equal(draftProblem(d), 'Give the role a name')
  assert.equal(draftProblem({ ...d, name: ' Sec ' }), 'Choose at least one action')
  const ok = { ...d, name: ' Security reviewer ', description: ' x ', actions: ['read'] }
  assert.equal(draftProblem(ok), '')
  assert.deepEqual(roleBody(ok), { name: 'Security reviewer', description: 'x', level: 'org', actions: ['read'] })
  assert.equal(emptyDraft({ id: 'crole_1', name: 'A', level: 'workspace', actions: ['read'] }).id, 'crole_1')
})

test('the list shows assignment counts and refuses delete while assigned', () => {
  const rows = roleRows([{ id: 'a', name: 'A', level: 'org', actions: ['read'], assignments: 0 }, { id: 'b', name: 'B', level: 'namespace', actions: [], assignments: 3 },
    { id: 'c', name: 'C', level: 'org', actions: [], assignments: 1 }])
  assert.deepEqual(rows.map(r => r.assignedText), ['Not assigned', 'Assigned 3 times', 'Assigned once'])
  assert.deepEqual(rows.map(r => r.canDelete), [true, false, false])
  assert.match(rows[1].deleteReason, /still assigned/)
})

test('the namespace admin template is the only built-in offered, as a template row', () => {
  const builtin = [{ id: 'admin', name: 'Admin', level: 'org', assignable: false }, { id: 'namespace_admin', name: 'Namespace admin', level: 'namespace', assignable: true, summary: 's' }]
  assert.deepEqual(builtinRows(builtin).filter(b => b.template).map(b => b.id), ['namespace_admin'])
  const choices = assignableRoles([{ id: 'crole_1', name: 'Reviewer', level: 'org' }], builtin)
  assert.deepEqual(choices.map(c => c.value), ['crole_1', 'namespace_admin'])
  assert.equal(choices[1].level, 'namespace')
})

test('the node picker follows the level', () => {
  const lk = { org: { id: 'org_default', name: 'Acme' }, departments: [{ id: 'dept_1', name: 'Eng' }], workspaces: [{ id: 'ws_1', name: 'One' }],
    nodes: [{ id: 'cat_a', kind: 'catalog', name: 'A' }, { id: 'ns_a', kind: 'namespace', name: 'Sales' }] }
  assert.deepEqual(nodeOptions('org', lk), [{ value: 'org_default', label: 'Acme' }])
  assert.deepEqual(nodeOptions('department', lk), [{ value: 'dept_1', label: 'Eng' }])
  assert.deepEqual(nodeOptions('workspace', lk), [{ value: 'ws_1', label: 'One' }])
  assert.deepEqual(nodeOptions('namespace', lk), [{ value: 'ns_a', label: 'Sales' }])
  assert.deepEqual(nodeOptions('galaxy', lk), [])
})

test('the assign form names what is missing and the request uses the role level as node kind', () => {
  assert.equal(assignProblem({ role: '', principal: '', node: '' }), 'Choose a role')
  assert.equal(assignProblem({ role: 'r', principal: '', node: '' }), 'Choose a person or group')
  assert.equal(assignProblem({ role: 'r', principal: 'p', node: '' }), 'Choose where it applies')
  assert.equal(assignProblem({ role: 'r', principal: 'p', node: 'n' }), '')
  assert.deepEqual(assignBody({ role: 'r', level: 'namespace', principal: 'p', node: 'n' }), { role_id: 'r', principal_id: 'p', node_kind: 'namespace', node_id: 'n' })
})

test('assignment rows and refusal sentences', () => {
  const [a] = assignmentRows([{ id: 'asg_1', role_id: 'crole_1', role_name: 'Reviewer', principal_id: 'grp_a', principal_name: 'Analysts', principal_kind: 'group',
    node_kind: 'namespace', node_id: 'ns_a', node_name: 'Sales', assigned_by: 'root', assigned_at: '2026-11-18T10:00:00+00:00' }])
  assert.deepEqual([a.who, a.whoKind, a.where, a.at], ['Analysts', 'Group', 'Namespace: Sales', '2026-11-18'])
  assert.match(refusalText('role_in_use'), /still assigned/)
  assert.match(refusalText('content_action', 'content'), /never part of a custom role: content/)
  assert.equal(refusalText('weird_code'), 'weird_code')
  assert.equal(reasonText(''), '')
})
