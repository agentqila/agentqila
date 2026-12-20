import test from 'node:test'
import assert from 'node:assert/strict'
import { stampText } from './viewLevel.js'
import { visibleTabs } from './pageTabs.js'

test('a leveled answer names its level and how many workspaces it rolls up; the one-workspace answer says nothing', () => {
  assert.equal(stampText({ level: 'department', workspaces: ['a', 'b', 'c'] }), 'Department level: rolled up over 3 workspaces')
  assert.equal(stampText({ level: 'org', workspaces: ['a'] }), 'Organization level: rolled up over 1 workspace')
  assert.equal(stampText({ total: 4 }), '')
  assert.equal(stampText(null), '')
})

test('an org-wide tab whose data the server rolls up stays open for a department admin, the others stay disabled', () => {
  const tabs = [{ id: 'tools', label: 'Tools', orgWide: true, leveled: true }, { id: 'guard', label: 'Guard', orgWide: true }]
  const dept = visibleTabs(tabs, { ctx: { mode: 'shared', role: 'viewer', org_wide: false, department_admin: true } })
  assert.deepEqual(dept.map(t => [t.id, t.disabled]), [['tools', false], ['guard', true]])
  const member = visibleTabs(tabs, { ctx: { mode: 'shared', role: 'operator', org_wide: false } })
  assert.deepEqual(member.map(t => [t.id, t.disabled]), [['tools', true], ['guard', true]])
  const org = visibleTabs(tabs, { ctx: { mode: 'shared', role: 'admin', org_wide: true } })
  assert.deepEqual(org.map(t => t.disabled), [false, false])
})

import { crumbs, meUnavailable, myRunsEmpty, offersSwitcher } from './viewLevel.js'

test('"Me" is a second level only where the server offers it on a run page', () => {
  const base = { ok: true, served: true, collapsed: false }
  assert.equal(offersSwitcher({ ...base, levels: ['workspace', 'user'], user: { offered: true, why: '' } }), true)
  assert.equal(offersSwitcher({ ...base, levels: ['workspace'], user: { offered: false, why: 'not_attributed' } }), false)
  assert.deepEqual(crumbs({ levels: ['workspace', 'user'] }, 'user').map(c => [c.level, c.label, c.current]), [['workspace', 'Workspace', false], ['user', 'Me', true]])
})

test('a page where runs carry no person says so once, as a disabled choice and as an empty state', () => {
  assert.match(meUnavailable({ ok: true, user: { offered: false, why: 'not_attributed' } }), /not attributed to people/)
  assert.equal(meUnavailable({ ok: true, user: { offered: true, why: '' } }), '')
  assert.equal(meUnavailable({ ok: true }), '')
  assert.match(myRunsEmpty({ level: 'user', attribution: { recorded: 0, mine: 0 } }), /not attributed to people/)
  assert.equal(myRunsEmpty({ level: 'user', attribution: { recorded: 5, mine: 0 } }), 'No runs of yours in this window.')
  assert.equal(myRunsEmpty({ level: 'workspace' }), '')
})
