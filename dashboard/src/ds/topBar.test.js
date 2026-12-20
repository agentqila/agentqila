import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { crumbPath, collapseCrumbs, eventBadge, eventsLabel, liveAria, LIVE_SHAPE, userLabel, scopeLabel, clockLabel } from './topBar.js'

const c = (...l) => l.map((label) => ({ label, to: '/' + label }))

test('breadcrumbs: short paths stay, long ones keep the first and last two, the middle is one ellipsis with the full path', () => {
  assert.deepEqual(collapseCrumbs(c('A', 'B', 'C', 'D')), c('A', 'B', 'C', 'D'))
  const long = c('Organization', 'General', 'Default', 'Connect an agent', 'Applications')
  const out = collapseCrumbs(long)
  assert.equal(out.length, 4)
  assert.equal(out[0].label, 'Organization')
  assert.equal(out[1].ellipsis, true)
  assert.deepEqual(out[1].hidden.map((x) => x.label), ['General', 'Default'])
  assert.equal(out[1].title, 'Organization / General / Default / Connect an agent / Applications')
  assert.deepEqual(out.slice(2).map((x) => x.label), ['Connect an agent', 'Applications'])
  assert.deepEqual(collapseCrumbs(null), [])
  assert.equal(crumbPath(c('a', 'b')), 'a / b')
})

test('events badge and label', () => {
  assert.equal(eventBadge(0), ''); assert.equal(eventBadge(undefined), '')
  assert.equal(eventBadge(7), '7'); assert.equal(eventBadge(999), '999'); assert.equal(eventBadge(1000), '999+')
  assert.equal(eventsLabel(0), '0 events'); assert.equal(eventsLabel(1), '1 event'); assert.equal(eventsLabel(1234), '1,234 events')
})

test('live indicator: text and shape in the accessible name, every state has its own shape', () => {
  assert.equal(liveAria('connected'), 'Live updates: connected (filled dot)')
  assert.match(liveAria('disconnected'), /square/)
  assert.equal(new Set(Object.values(LIVE_SHAPE)).size, 3)
})

test('user and scope labels', () => {
  assert.equal(userLabel({ username: 'demo-admin', role: 'admin' }), 'demo-admin, admin')
  assert.equal(userLabel(null), 'user, viewer')
  assert.equal(scopeLabel('All bound catalogs'), 'Scope: All bound catalogs')
})

test('top bar source: one row that never wraps, every icon control named', () => {
  const right = readFileSync(new URL('../components/TopBarRight.jsx', import.meta.url), 'utf8')
  for (const t of ['eventsLabel', 'userLabel', 'clockLabel', 'aria-label="Search pages', 'Ctrl+K', 'flex-nowrap']) assert.ok(right.includes(t), t)
  // both bars (shared TopBar and local Header) use the one shared cluster and the compact live indicator, in one row
  for (const f of ['TopBar.jsx', 'Header.jsx']) {
    const src = readFileSync(new URL('../components/' + f, import.meta.url), 'utf8')
    assert.match(src, /<TopBarRight/, f); assert.match(src, /<LiveUpdates glow compact/, f); assert.match(src, /flex-nowrap/, f)
    assert.doesNotMatch(src, /\} events|>logout</, f)
  }
  const bc = readFileSync(new URL('../components/ds/Breadcrumbs.jsx', import.meta.url), 'utf8')
  assert.match(bc, /collapseCrumbs/); assert.match(bc, /whitespace-nowrap/)
})

test('clock label carries the time in words', () => {
  assert.match(clockLabel(new Date(2026, 10, 15, 11, 8, 51)), /^Local time: .*8.*51/)
  assert.equal(clockLabel(null), 'Local time: unknown')
})

import { crumbKind } from './topBar.js'
test('crumbKind names the levels of a workspace page and leaves pages alone', () => {
  assert.equal(crumbKind({ label: 'Default', to: '/w/ws_default/' }, '/w/ws_default/overview').kind, 'Workspace')
  assert.equal(crumbKind({ label: 'General', to: '/account/departments' }, '/w/ws_default/overview').kind, 'Department')
  assert.equal(crumbKind({ label: 'Organization', to: '/account' }, '/w/ws_default/overview').kind, 'Organization')
  assert.equal(crumbKind({ label: 'Overview', to: '/w/ws_default/overview' }, '/w/ws_default/overview'), null)
  assert.equal(crumbKind({ label: 'Runs', to: '/runs' }, '/runs'), null)
})
