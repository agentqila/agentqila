import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { workspaceShellOn, localWorkspacesOn, loadsWorkspaces, sharedOnlyCopy, sharedOnlyFrom, SHARED_ONLY_COPY, probeUrl, LOCAL_PROBES,
  LOCAL_BANNER, LOCAL_TOKENS_NOTE, tokensNoteFor } from './workspaceMode.js'
import { navFor, accountNav, accountNavFor, workspaceNav, workspaceNavFor } from '../shell.js'
import { FOLDED } from './navLayout.js'

const LOCAL_ON = { mode: 'local', role: 'admin', workspace_ui: true }
const LOCAL_OFF = { mode: 'local', role: 'admin', workspace_ui: false }
const LOCAL_OLD = { mode: 'local', role: 'admin' }  // an older server: no such field
const SHARED = { mode: 'shared', role: 'admin', org_wide: true }

test('workspaceShellOn: shared always, local only with workspace_ui === true', () => {
  assert.equal(workspaceShellOn(SHARED), true)
  assert.equal(workspaceShellOn({ mode: 'shared', workspace_ui: false }), true)
  assert.equal(workspaceShellOn(LOCAL_ON), true)
  assert.equal(workspaceShellOn(LOCAL_OFF), false)
  assert.equal(workspaceShellOn(LOCAL_OLD), false)
  assert.equal(workspaceShellOn({ mode: 'local', workspace_ui: 'true' }), false)  // not a boolean true
  assert.equal(workspaceShellOn({ mode: 'local', workspace_ui: 1 }), false)
  assert.equal(workspaceShellOn({ mode: 'weird', workspace_ui: true }), false)
  for (const bad of [null, undefined, 0, 'local', []]) assert.equal(workspaceShellOn(bad), false)
})

test('localWorkspacesOn and loadsWorkspaces', () => {
  assert.equal(localWorkspacesOn(LOCAL_ON), true)
  assert.equal(localWorkspacesOn(LOCAL_OFF), false)
  assert.equal(localWorkspacesOn(SHARED), false)
  assert.equal(loadsWorkspaces(LOCAL_ON), true)
  assert.equal(loadsWorkspaces(LOCAL_OLD), false)
  assert.equal(loadsWorkspaces(SHARED), true)
})

test("flag off or older server: navFor is exactly today's output (baseline recorded before L2)", () => {
  const base = JSON.parse(readFileSync(new URL('./localNavBaseline.json', import.meta.url), 'utf8'))
  let n = 0
  for (const area of ['dashboard', 'catalog', 'admin']) {
    for (const ctx of [{ mode: 'local', role: 'admin' }, { mode: 'local', role: 'viewer' }, { mode: 'local' }, null]) {
      const got = JSON.parse(JSON.stringify(navFor(area, ctx)))
      assert.deepEqual(got, base[`${area}|${JSON.stringify(ctx)}`], `${area} ${JSON.stringify(ctx)}`)
      n++
    }
  }
  assert.equal(n, 12)
  // the new flag does not change the legacy sidebar either
  for (const ctx of [LOCAL_ON, LOCAL_OFF]) {
    assert.deepEqual(navFor('dashboard', ctx), navFor('dashboard', LOCAL_OLD))
  }
})

const links = nav => nav.flatMap(s => s.items.map(i => i.to))

test('accountNavFor: shared unchanged; local admin gets the local variant; non-admin and flag off get none', () => {
  assert.equal(accountNavFor(SHARED), accountNav)
  assert.equal(accountNavFor(null), accountNav)
  const admin = links(accountNavFor(LOCAL_ON))
  for (const want of ['/account/workspaces', '/account/departments', '/account/users', '/account/groups', '/account/roles', '/account/access-reviews',
    '/account/catalogs', '/account/tokens', '/account/audit', '/settings/configuration']) assert.ok(admin.includes(want), want)
  assert.ok(accountNavFor(LOCAL_ON).flatMap(s => s.items).some(i => (i.tabs || []).some(t => t.to === '/settings/privacy')), 'Content privacy is a tab of the Instance settings row')
  // Control tower is the Observe row and /settings the Workspace settings row of the workspace sidebar: the console does not list them again
  for (const gone of ['/account/tools', '/account/capabilities', '/account/agents', '/account/monitor', '/account/cost', '/account/settings', '/control-tower', '/settings']) assert.ok(!admin.includes(gone), gone)
  assert.deepEqual(accountNavFor({ ...LOCAL_ON, role: 'operator' }), [])
  assert.deepEqual(accountNavFor({ ...LOCAL_ON, role: 'viewer' }), [])
  assert.deepEqual(accountNavFor(LOCAL_OFF), [])
  assert.deepEqual(accountNavFor(LOCAL_OLD), [])
  // every local item is one of the shared items (same design); the instance Settings pages point at their local /settings URLs
  const shared = new Set(links(accountNav))
  for (const to of admin) assert.ok(shared.has(to) || to.startsWith('/settings/'), to)
})

test('workspaceNavFor: shared unchanged; local adds Control tower in place of the workspace roll-up; flag off unchanged', () => {
  // the rows folded into another page (ds/navLayout.js FOLDED: Tools under Explore) have no sidebar row while their host is shown
  const unfolded = (ws) => workspaceNav(ws).map(s => ({ ...s, items: s.items.filter(i => !FOLDED[i.key]) }))
  assert.deepEqual(workspaceNavFor('ws_a', SHARED), unfolded('ws_a'))
  assert.deepEqual(workspaceNavFor('ws_default', LOCAL_OFF), unfolded('ws_default'))
  assert.deepEqual(workspaceNavFor('ws_default', LOCAL_OLD), unfolded('ws_default'))
  const local = workspaceNavFor('ws_default', LOCAL_ON)
  assert.deepEqual(links(local).slice(0, 3), ['/w/ws_default', '/w/ws_default/connect', '/w/ws_default/runs'])
  assert.ok(links(local).includes('/control-tower') && !links(local).includes('/w/ws_default/monitor'), 'the local roll-up (Context catalog group) takes the place of the workspace roll-up row')
  assert.equal(links(local).length, links(unfolded('ws_default')).length, 'the local roll-up takes the place of the workspace roll-up row')
  // for a non-admin the workspace nav is the same (Control tower is open to every local account, as today)
  assert.deepEqual(links(workspaceNavFor('ws_default', { ...LOCAL_ON, role: 'viewer' })), links(local))
})

test('sharedOnlyCopy: the specific sentence per code', () => {
  assert.equal(sharedOnlyCopy('needs_identity_provider').body, 'Sign-in through an identity provider (SSO) is managed in shared mode. This install signs in with local accounts.')
  assert.equal(sharedOnlyCopy('needs_hosted_control_plane').body, 'Connectors and gateways need a hosted control plane (shared mode).')
  assert.equal(sharedOnlyCopy('single_user_install').body, 'Applications and projects need workspaces: use a shared install, or switch workspaces on for this local install.')
  assert.match(sharedOnlyCopy('needs_multiple_organizations').body, /one organization/)
  const off = sharedOnlyCopy('workspaces_switched_off')
  assert.equal(off.body, 'Workspaces are switched off on this install (CC_LOCAL_WORKSPACES=off).')
  assert.match(off.how, /CC_LOCAL_WORKSPACES/)
  assert.match(off.how, /restart/)
  // every code has its own title; none repeats the blanket line
  const titles = Object.values(SHARED_ONLY_COPY).map(c => c.title)
  assert.equal(new Set(titles).size, titles.length)
  for (const c of Object.values(SHARED_ONLY_COPY)) assert.doesNotMatch(c.title + c.body, /^Available in shared mode/)
  // unknown code: the server's reason, else a plain default
  assert.equal(sharedOnlyCopy('something_new', 'The server says so.').body, 'The server says so.')
  assert.equal(sharedOnlyCopy('something_new').body, 'This page needs a shared install.')
  assert.equal(sharedOnlyCopy(undefined, '').title, 'Not available on this install')
})

test('sharedOnlyFrom: reads both body shapes, 404 only', () => {
  assert.deepEqual(sharedOnlyFrom(404, { error: 'not found', code: 'needs_hosted_control_plane', reason: 'r' }), { code: 'needs_hosted_control_plane', reason: 'r' })
  assert.deepEqual(sharedOnlyFrom(404, { error: 'single_user_install', reason: 'x' }), { code: 'single_user_install', reason: 'x' })
  assert.equal(sharedOnlyFrom(403, { code: 'needs_identity_provider' }), null)
  assert.equal(sharedOnlyFrom(404, { error: 'not found' }), null)
  assert.equal(sharedOnlyFrom(404, { code: 'workspace_not_found' }), null)
  assert.equal(sharedOnlyFrom(404, null), null)
  assert.equal(sharedOnlyFrom(200, { code: 'needs_identity_provider' }), null)
})

test('probe table and the fixed local sentences', () => {
  assert.equal(probeUrl('wsProjects', 'ws_default'), '/api/w/ws_default/projects')
  assert.equal(probeUrl('wsTools', 'a b'), '/api/w/a%20b/tools')
  assert.equal(probeUrl('accountIdentity'), '/api/account/identity/settings')
  assert.equal(probeUrl('nope'), null)
  for (const k of Object.keys(LOCAL_PROBES)) assert.ok(probeUrl(k, 'w').startsWith('/api/'))
  assert.equal(LOCAL_BANNER, 'Local install: workspaces and departments organize and budget your work. They are not a security boundary: one administrator sees everything.')
  assert.match(LOCAL_TOKENS_NOTE, /attributes each request to a workspace/)
  assert.match(tokensNoteFor('require_token'), /refused [(]401[)]/)
  assert.match(tokensNoteFor('attribute_only'), /still served/)
  assert.doesNotMatch(tokensNoteFor(null), /refused/)
})
