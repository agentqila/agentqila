import test from 'node:test'
import assert from 'node:assert/strict'
import { crumbs, forgetLevel, levelName, loadLevel, monitorChoice, monitorLanding, monitorPage, offersSwitcher, onPage, reconcile,
  rollupLabel, saveLevel } from './viewLevel.js'
import { childRows, addsUp } from './levelChildren.js'
import { createScopeController, isLeveledPath, scopedFetch, LEVEL_HEADER, DEPARTMENT_HEADER, validLevel } from '../scopeState.js'
import { NAV_PAGES } from './navLayout.js'

const mem = () => { const m = new Map(); return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k) } }

const ws = (id, name, department_id) => ({ id, name, department_id })
const org = { ok: true, served: true, collapsed: false, levels: ['org', 'department', 'workspace'], default_level: 'org',
  departments: [{ id: 'dep_f', name: 'Finance', workspaces: ['ws_1', 'ws_2'] }, { id: 'dep_o', name: 'Ops', workspaces: ['ws_3'] }],
  workspaces: [ws('ws_1', 'F1', 'dep_f'), ws('ws_2', 'F2', 'dep_f'), ws('ws_3', 'O1', 'dep_o')] }
const dep = { ok: true, served: true, collapsed: false, levels: ['department', 'workspace'], default_level: 'department',
  departments: [org.departments[0]], workspaces: [org.workspaces[0], org.workspaces[1]] }
const member = { ok: true, served: true, collapsed: true, levels: ['workspace'], default_level: 'workspace', departments: [], workspaces: [org.workspaces[0]] }

test('the switcher is drawn only when the server offers more than one level on a page it rolls up (measure 14)', () => {
  assert.equal(offersSwitcher(org), true)
  assert.equal(offersSwitcher(dep), true)
  assert.equal(offersSwitcher(member), false, 'a plain member: one level, nothing to switch')
  assert.equal(offersSwitcher({ ...org, served: false }), false, 'a page the server does not roll up')
  assert.equal(offersSwitcher({ ...org, collapsed: true }), false, 'a local single user')
  assert.equal(offersSwitcher(null), false)
  assert.equal(offersSwitcher({ ok: true, served: true, levels: ['workspace', 'user'] }), false, 'the personal level is not a second level unless the server offers it (S8)')
})

test('reconcile: remembered level kept, stale level falls back with a note, default is today\'s workspace when pickable', () => {
  assert.deepEqual(reconcile(org, { level: 'org', department: '' }, 'ws_1'), { level: 'org', department: '', note: '' })
  assert.deepEqual(reconcile(org, { level: 'department', department: 'dep_o' }, 'ws_1'), { level: 'department', department: 'dep_o', note: '' })
  // a remembered level the person no longer holds: the highest they do, visibly
  const stale = reconcile(dep, { level: 'org', department: '' }, 'ws_1')
  assert.equal(stale.level, 'workspace')
  assert.match(stale.note, /cannot view the Organization level here; showing Workspace/)
  // a remembered department that is not theirs: not trusted
  assert.equal(reconcile(dep, { level: 'department', department: 'dep_o' }, 'ws_1').level, 'workspace')
  // nothing remembered: the workspace they are in when they may pick it, else the server's default
  assert.equal(reconcile(org, null, 'ws_1').level, 'workspace')
  assert.equal(reconcile(dep, null, 'ws_default').level, 'department', 'a department admin with no membership lands on their department')
  assert.deepEqual(reconcile(member, { level: 'org' }, 'ws_1'), { level: '', department: '', note: '' }, 'no switcher: no header, no note')
})

test('the remembered choice is per page, survives storage that works and tolerates storage that does not', () => {
  const s = mem()
  assert.equal(loadLevel('overview', s), null)
  saveLevel('overview', 'department', 'dep_f', s)
  saveLevel('cost', 'org', '', s)
  assert.deepEqual(loadLevel('overview', s), { level: 'department', department: 'dep_f' })
  assert.deepEqual(loadLevel('cost', s), { level: 'org', department: '' })
  forgetLevel(s)
  assert.equal(loadLevel('overview', s), null)
  const broken = { getItem() { throw new Error('x') }, setItem() { throw new Error('x') }, removeItem() { throw new Error('x') } }
  assert.equal(loadLevel('overview', broken), null)
  assert.doesNotThrow(() => saveLevel('overview', 'org', '', broken))
  assert.doesNotThrow(() => forgetLevel(broken))
  const junk = mem(); junk.setItem('cc_view_level', '[1,2]')
  assert.equal(loadLevel('overview', junk), null)
})

test('every figure is labelled with its level and child count (D5)', () => {
  assert.equal(rollupLabel(org, 'org'), 'Organization: 3 workspaces')
  assert.equal(rollupLabel(org, 'department', 'dep_f'), 'Department: Finance, 2 workspaces')
  assert.equal(rollupLabel(dep, 'department'), 'Department: Finance, 2 workspaces')
  assert.equal(rollupLabel(org, 'department'), 'Departments: Finance, Ops, 3 workspaces')
  assert.equal(rollupLabel({ ...org, workspaces: [ws('ws_1', 'F1', 'dep_f')] }, 'org'), 'Organization: 1 workspace')
  assert.equal(rollupLabel(org, 'workspace'), 'Workspace')
  assert.equal(levelName('user'), 'Me')
})

test('the breadcrumb lists only the levels held, with the current one marked', () => {
  assert.deepEqual(crumbs(org, 'department').map(c => [c.level, c.current]), [['org', false], ['department', true], ['workspace', false]])
  assert.deepEqual(crumbs(dep, 'workspace').map(c => c.level), ['department', 'workspace'])
  assert.deepEqual(crumbs(member, 'workspace').map(c => c.level), ['workspace'])
})

test('the level header goes out only while the person is on the page that chose it', () => {
  assert.equal(onPage('overview', '/'), true)
  assert.equal(onPage('overview', '/w/ws_1/'), true)
  assert.equal(onPage('overview', '/runs'), false)
  assert.equal(onPage('cost', '/cost'), true)
  assert.equal(onPage('cost', '/w/ws_1/cost/savings'), true, 'a tab of the page')
  assert.equal(onPage('cost', '/costly'), false)
  assert.equal(onPage('no-such-page', '/'), false)
  assert.ok(Object.keys(NAV_PAGES).includes('control-tower'))
})

test('Control tower landing and drill-down for the three viewers', () => {
  // an org admin lands on the organization and drills to a department or workspace
  assert.equal(monitorLanding(org, { level: 'org' }), null)
  assert.equal(monitorPage('org'), '/account/monitor')
  assert.equal(monitorChoice(org, 'department', 'dep_o'), '/account/departments/dep_o/monitor')
  assert.equal(monitorChoice(org, 'workspace', 'dep_f'), '/w/ws_1/monitor', 'the first workspace of the department being looked at')
  // a department admin who opens the org page lands on their department, and sees only its workspaces
  assert.equal(monitorLanding(dep, { level: 'org' }), '/account/departments/dep_f/monitor')
  assert.equal(monitorLanding(dep, { level: 'department', id: 'dep_f' }), null)
  assert.equal(monitorLanding(dep, { level: 'department', id: 'dep_o' }), '/account/departments/dep_f/monitor', 'another department is not theirs')
  assert.equal(monitorLanding(dep, { level: 'workspace', id: 'ws_3' }), '/account/departments/dep_f/monitor')
  assert.deepEqual(dep.workspaces.map(w => w.id), ['ws_1', 'ws_2'])
  // a workspace admin lands on their workspace
  assert.equal(monitorLanding(member, { level: 'org' }), null, 'collapsed: the server answers; nothing to redirect')
  const wsOnly = { ...member, collapsed: false, levels: ['workspace'] }
  assert.equal(monitorLanding(wsOnly, { level: 'org' }), '/w/ws_1/monitor')
  assert.equal(monitorLanding(wsOnly, { level: 'workspace', id: 'ws_1' }), null)
  assert.equal(monitorPage('workspace', ''), null)
})

test('the child table adds up to the totals above it', () => {
  const data = { runs: { count: 5 }, spend: { requests: 7 }, children: [
    { workspace: 'ws_1', name: 'F1', runs: 3, requests: 4, cost: 0.5 }, { workspace: 'ws_2', name: 'F2', runs: 2, requests: 3, cost: 0.25 }] }
  const { rows, total } = childRows(data)
  assert.equal(rows.length, 2)
  assert.deepEqual(total, { runs: 5, requests: 7, cost: 0.75 })
  assert.equal(addsUp(data), true)
  assert.equal(addsUp({ ...data, runs: { count: 6 } }), false, 'a table that does not add up must not say it does')
  assert.deepEqual(childRows({ runs: { count: 3 } }).rows, [], 'a one-workspace answer has no child table')
  assert.equal(addsUp({}), false)
})

// -- the transport (scopeState.js) ------------------------------------------------------------------------------------

test('changing the level aborts requests in flight, bumps the epoch and tells listeners, like a scope change', () => {
  const ctrl = createScopeController()
  const a = ctrl.begin()
  const heard = []
  ctrl.subscribe((_s, epoch) => heard.push(epoch))
  assert.equal(ctrl.changeLevel('department', 'dep_f'), true)
  assert.ok(a.signal.aborted)
  assert.deepEqual(heard, [1])
  assert.equal(ctrl.level, 'department')
  assert.equal(ctrl.department, 'dep_f')
  assert.equal(ctrl.changeLevel('department', 'dep_f'), false, 'same level: nothing aborted')
  assert.equal(ctrl.changeLevel('galaxy'), false)
  assert.equal(ctrl.changeLevel('org', 'dep_x'), true)
  assert.equal(ctrl.department, '', 'a department belongs to the department level only')
  assert.equal(ctrl.changeLevel(''), true)
  assert.ok(validLevel('') && validLevel('user') && !validLevel('Org'))
})

test('the level header is sent to the leveled routes only, only while the gate says so, and never when no level is chosen', async () => {
  const ctrl = createScopeController()
  ctrl.setLeveledRoutes(['/api/runs', '/api/overview'])
  const seen = []
  const f = (url, opts) => { seen.push([url, opts.headers[LEVEL_HEADER], opts.headers[DEPARTMENT_HEADER]]); return Promise.resolve({ ok: true }) }
  await scopedFetch(ctrl, f, '/api/runs')
  ctrl.changeLevel('department', 'dep_f')
  await scopedFetch(ctrl, f, '/api/runs?limit=5')
  await scopedFetch(ctrl, f, '/api/overview')
  await scopedFetch(ctrl, f, '/api/runs/running')  // another route: never the level
  await scopedFetch(ctrl, f, '/api/me/view-scopes?page=runs')
  ctrl.setLevelGate(() => false)  // the person left the page that chose the level
  await scopedFetch(ctrl, f, '/api/runs')
  assert.deepEqual(seen, [['/api/runs', undefined, undefined], ['/api/runs?limit=5', 'department', 'dep_f'], ['/api/overview', 'department', 'dep_f'],
    ['/api/runs/running', undefined, undefined], ['/api/me/view-scopes?page=runs', undefined, undefined], ['/api/runs', undefined, undefined]])
  assert.equal(isLeveledPath('/api/runs?x=1', ['/api/runs']), true)
  assert.equal(isLeveledPath('/api/runs/1', ['/api/runs']), false)
  assert.equal(isLeveledPath('/api/runs', []), false)
})

test('a new workspace starts again at no level', () => {
  const ctrl = createScopeController()
  ctrl.changeLevel('org')
  ctrl.changeWorkspace('ws_a')
  assert.equal(ctrl.level, '')
})
