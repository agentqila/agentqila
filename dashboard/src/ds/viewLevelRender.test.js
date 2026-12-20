// The level switcher and the child table: empty, error, data, the three kinds of viewer, keyboard and ARIA markers. Effects do
// not run in a server render, so the answers are seeded through `initial`.
import test from 'node:test'
import assert from 'node:assert/strict'
import { renderEntry, P, text } from './ssrHarness.js'

const ws = (id, name, department_id) => ({ id, name, department_id })
const org = { ok: true, served: true, collapsed: false, levels: ['org', 'department', 'workspace'], default_level: 'org',
  departments: [{ id: 'dep_f', name: 'Finance', workspaces: ['ws_1', 'ws_2'] }, { id: 'dep_o', name: 'Ops', workspaces: ['ws_3'] }],
  workspaces: [ws('ws_1', 'F1', 'dep_f'), ws('ws_2', 'F2', 'dep_f'), ws('ws_3', 'O1', 'dep_o')] }
const dep = { ...org, levels: ['department', 'workspace'], default_level: 'department', departments: [org.departments[0]], workspaces: [org.workspaces[0], org.workspaces[1]] }
const member = { ok: true, served: true, collapsed: true, levels: ['workspace'], default_level: 'workspace', departments: [], workspaces: [org.workspaces[0]] }

test('render: the switcher for an org admin, a department admin, a plain member, an error and the child table', async () => {
  const h = await renderEntry(`import React from 'react'
import { renderToString } from 'react-dom/server'
import ViewLevelSwitcher from ${P('components', 'ds', 'ViewLevelSwitcher.jsx')}
import LevelChildren from ${P('components', 'ds', 'LevelChildren.jsx')}
const R = (initial) => renderToString(<ViewLevelSwitcher page="overview" initial={initial} />)
const org = ${JSON.stringify(org)}, dep = ${JSON.stringify(dep)}, member = ${JSON.stringify(member)}
console.log('@@' + JSON.stringify({
  loading: R({ options: null, state: 'loading', level: '' }),
  orgAdmin: R({ options: org, state: 'ready', level: 'department', department: 'dep_f' }),
  orgAdminOrg: R({ options: org, state: 'ready', level: 'org' }),
  depAdmin: R({ options: dep, state: 'ready', level: 'department', department: '' }),
  twoDepts: R({ options: { ...org, levels: ['department', 'workspace'] }, state: 'ready', level: 'department', department: '' }),
  member: R({ options: member, state: 'ready', level: '' }),
  local: R({ options: { ...org, collapsed: true }, state: 'ready', level: '' }),
  failed: R({ options: null, state: 'error', level: '' }),
  fellBack: R({ options: dep, state: 'ready', level: 'workspace', note: 'You cannot view the Organization level here; showing Workspace.' }),
  children: renderToString(<LevelChildren data={{ runs: { count: 5 }, spend: { requests: 7 }, children: [
    { workspace: 'ws_1', name: 'F1', runs: 3, requests: 4, cost: 0.5 }, { workspace: 'ws_2', name: 'F2', runs: 2, requests: 3, cost: 0.25 }] }} />),
  noChildren: renderToString(<LevelChildren data={{ runs: { count: 5 } }} />),
}))`)
  // loading: nothing is drawn yet (no flash of a switcher, no spinner for a control that may not exist)
  assert.equal(text(h.loading), '')
  // org admin: all three levels as buttons, the current one is aria-current, the roll-up is named with its child count
  assert.ok(h.orgAdmin.includes('aria-label="View level"'))
  for (const l of ['org', 'department', 'workspace']) assert.ok(h.orgAdmin.includes(`data-testid="view-level-${l}"`), l)
  assert.match(h.orgAdmin, /data-testid="view-level-department"[^>]*aria-current="true"|aria-current="true"[^>]*data-testid="view-level-department"/)
  assert.equal((h.orgAdmin.match(/aria-current="true"/g) || []).length, 1)
  assert.match(text(h.orgAdmin), /Department: Finance, 2 workspaces/)
  assert.match(text(h.orgAdminOrg), /Organization: 3 workspaces/)
  assert.ok(h.orgAdmin.includes('data-testid="view-level-department"') && h.orgAdmin.includes('Department'), 'a select of departments for an org admin')
  assert.match(text(h.orgAdmin), /Panels that are not rolled up yet still show the workspace you are in/, 'honest about what is not rolled up')
  // department admin: no Organization button; their department only
  assert.ok(!h.depAdmin.includes('data-testid="view-level-org"'))
  assert.match(text(h.depAdmin), /Department: Finance, 2 workspaces/)
  assert.ok(!h.depAdmin.includes('Ops'))
  // two departments held: a select to pick one, with "All of mine"
  assert.ok(h.twoDepts.includes('data-testid="view-level-department"') && text(h.twoDepts).includes('All of mine (2)'))
  // a plain member and a local single user: nothing visible (measure 14)
  // (no switcher: the wrapper carries a one-line why instead, see LevelNote)
  assert.equal(text(h.member), 'You see your own workspace.')
  assert.ok(!h.member.includes('aria-label="View level"') && !h.local.includes('aria-label="View level"'))
  assert.ok(!h.member.includes('view-level-org') && !h.local.includes('view-level-org'))
  // a failed read says so and does not pretend to offer a level
  assert.ok(h.failed.includes('role="status"') && text(h.failed).includes('showing the workspace'))
  assert.ok(!h.failed.includes('view-level-org'))
  // a stale remembered level: the fall-back is visible
  assert.ok(h.fellBack.includes('data-testid="view-level-note"') && text(h.fellBack).includes('You cannot view the Organization level here'))
  assert.ok(!h.fellBack.includes('Panels that are not rolled up'), 'the workspace level is the page as it was')
  // the child table: one row per workspace and a total that is the sum of the rows
  assert.ok(h.children.includes('data-testid="level-child-ws_1"') && h.children.includes('data-testid="level-child-ws_2"'))
  assert.match(text(h.children), /All 2 workspaces\s+5\s+7\s+\$0\.7500/)
  assert.equal(h.noChildren, '', 'a one-workspace answer has no child table')
})

test('render: the Control tower levels navigate instead of changing a header', async () => {
  const h = await renderEntry(`import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import ControlTowerLevels from ${P('components', 'ds', 'ControlTowerLevels.jsx')}
const org = ${JSON.stringify(org)}, dep = ${JSON.stringify(dep)}
const R = (at, options) => renderToString(<MemoryRouter><ControlTowerLevels at={at} initial={{ options }} /></MemoryRouter>)
console.log('@@' + JSON.stringify({
  orgOnOrg: R({ level: 'org' }, org),
  orgOnDept: R({ level: 'department', id: 'dep_o' }, org),
  depOnDept: R({ level: 'department', id: 'dep_f' }, dep),
  depOnWs: R({ level: 'workspace', id: 'ws_2' }, dep),
}))`)
  assert.match(text(h.orgOnOrg), /Organization: 3 workspaces/)
  assert.ok(h.orgOnOrg.includes('data-testid="view-level-org"') && h.orgOnOrg.includes('data-testid="view-level-workspace"'))
  assert.match(text(h.orgOnDept), /Department: Ops, 1 workspace/)
  assert.match(text(h.depOnDept), /Department: Finance, 2 workspaces/)
  assert.ok(!h.depOnDept.includes('data-testid="view-level-org"'), 'a department admin has no organization level')
  // a workspace page of the department: the workspace select lists only that department's workspaces
  assert.ok(h.depOnWs.includes('data-testid="view-level-workspace"') && text(h.depOnWs).includes('F1') && !text(h.depOnWs).includes('O1'))
})
