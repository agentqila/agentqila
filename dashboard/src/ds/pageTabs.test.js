import test from 'node:test'
import assert from 'node:assert/strict'
import { visibleTabs, activeTab, pageAllExcluded, tabFromLocation, tabHref, tabExcludedBy, LIMITED_REASON } from './pageTabs.js'
import { excludedMap, PATH_CAPABILITY } from './capability.js'
import { navFor } from '../shell.js'

const TABS = [
  { id: 'feed', label: 'Feed', capability: 'feature:anomaly-detector' },
  { id: 'open', label: 'Open', capability: 'ui:incidents' },
  { id: 'agent', label: 'Flagged agent', capability: ['ui:incidents', 'feature:anomaly-detector'] },
  { id: 'admin', label: 'Admin actions', adminOnly: true },
  { id: 'org', label: 'Org view', orgWide: true },
  { id: 'plain', label: 'Plain' },
]
const ex = (...ids) => excludedMap({ excluded: ids.map((id) => ({ id, level: 'org', rule: 'x' })) })
const ids = (l) => l.map((t) => t.id)

test('visibleTabs: an admin-only tab is omitted, not disabled, for a non-admin', () => {
  assert.deepEqual(ids(visibleTabs(TABS, { ctx: { mode: 'local', role: 'viewer' } })), ['feed', 'open', 'agent', 'org', 'plain'])
  assert.deepEqual(ids(visibleTabs(TABS, { ctx: { mode: 'local', role: 'admin' } })), ['feed', 'open', 'agent', 'admin', 'org', 'plain'])
  assert.deepEqual(ids(visibleTabs(TABS)), ['feed', 'open', 'agent', 'org', 'plain'])
})

test('visibleTabs: an excluded ui:* / feature:* id hides exactly its tabs', () => {
  assert.deepEqual(ids(visibleTabs(TABS, { excluded: ex('feature:anomaly-detector'), ctx: { role: 'admin' } })), ['open', 'admin', 'org', 'plain'])
  assert.deepEqual(ids(visibleTabs(TABS, { excluded: ex('ui:incidents'), ctx: { role: 'admin' } })), ['feed', 'admin', 'org', 'plain'])
  assert.deepEqual(ids(visibleTabs(TABS, { excluded: ex('ui:connect'), ctx: { role: 'admin' } })), ids(TABS))
  assert.equal(tabExcludedBy(TABS[2], ex('feature:anomaly-detector')), 'feature:anomaly-detector')
  assert.equal(tabExcludedBy(TABS[5], ex('ui:incidents')), '')
})

test('visibleTabs: a limited principal sees orgWide tabs disabled with the nav reason', () => {
  const ctx = { mode: 'shared', role: 'viewer', org_wide: false }
  const org = visibleTabs(TABS, { ctx }).find((t) => t.id === 'org')
  assert.equal(org.disabled, true)
  assert.equal(org.reason, LIMITED_REASON)
  const navItem = navFor('dashboard', ctx)[0].items.find((i) => i.orgWide)
  assert.equal(navItem.reason, LIMITED_REASON, 'same words as the sidebar')
  assert.equal(visibleTabs(TABS, { ctx: { mode: 'shared', role: 'viewer', org_wide: true } }).find((t) => t.id === 'org').disabled, false)
  assert.equal(visibleTabs(TABS, { ctx: { mode: 'local', role: 'viewer' } }).find((t) => t.id === 'org').disabled, false)
})

test('pageAllExcluded: only when every tab is excluded', () => {
  const two = [{ id: 'a', capability: 'ui:incidents' }, { id: 'b', capability: 'feature:anomaly-detector' }]
  assert.equal(pageAllExcluded(two, ex('ui:incidents')), false)
  assert.equal(pageAllExcluded(two, ex('ui:incidents', 'feature:anomaly-detector')), true)
  assert.equal(pageAllExcluded([{ id: 'a' }], ex('ui:incidents')), false)
  assert.equal(pageAllExcluded([], ex('ui:incidents')), false)
})

test('activeTab: default, requested, unknown, excluded, denied', () => {
  const admin = { ctx: { role: 'admin' }, defaultId: 'open' }
  assert.deepEqual(activeTab(TABS, '', admin), { id: 'open', status: 'ok' })
  assert.deepEqual(activeTab(TABS, 'plain', admin), { id: 'plain', status: 'ok' })
  assert.deepEqual(activeTab(TABS, 'nope', admin), { id: 'open', status: 'unknown' })
  assert.deepEqual(activeTab(TABS, 'feed', { ...admin, excluded: ex('feature:anomaly-detector') }), { id: '', status: 'excluded' })
  assert.deepEqual(activeTab(TABS, 'admin', { ctx: { role: 'viewer' }, defaultId: 'open' }), { id: 'open', status: 'denied' })
  assert.deepEqual(activeTab(TABS, 'org', { ctx: { mode: 'shared', role: 'viewer', org_wide: false }, defaultId: 'plain' }), { id: 'plain', status: 'denied' })
  assert.deepEqual(activeTab(TABS, '', { ...admin, excluded: ex('ui:incidents') }), { id: 'feed', status: 'ok' })
  assert.equal(activeTab(TABS, '', { excluded: ex('ui:incidents', 'feature:anomaly-detector') }).id, 'org')
  assert.deepEqual(activeTab([{ id: 'a', capability: 'ui:incidents' }], '', { excluded: ex('ui:incidents') }), { id: '', status: 'none' })
})

test('the ui:* ids that gate a page today still gate its tab (PATH_CAPABILITY ids are valid tab capabilities)', () => {
  for (const [path, id] of PATH_CAPABILITY) {
    const tab = [{ id: 't', capability: id }, { id: 'other' }]
    assert.deepEqual(ids(visibleTabs(tab, { excluded: ex(id) })), ['other'], path)
  }
})

test('tabFromLocation / tabHref: path mode', () => {
  assert.equal(tabFromLocation({ mode: 'path', base: '/cost', pathname: '/cost/limits' }), 'limits')
  assert.equal(tabFromLocation({ mode: 'path', base: '/cost', pathname: '/cost' }), '')
  assert.equal(tabFromLocation({ mode: 'path', base: '/cost', pathname: '/cost/limits/' }), 'limits')
  assert.equal(tabFromLocation({ mode: 'path', base: '/w/ws1/cost', pathname: '/w/ws1/cost/agents' }), 'agents')
  assert.equal(tabFromLocation({ mode: 'path', base: '/cost', pathname: '/costly/limits' }), '')
  assert.equal(tabHref({ mode: 'path', base: '/cost', id: 'limits', defaultId: 'savings', search: '?range=7d', hash: '#x' }), '/cost/limits?range=7d#x')
  assert.equal(tabHref({ mode: 'path', base: '/cost', id: 'savings', defaultId: 'savings' }), '/cost')
  assert.equal(tabHref({ mode: 'path', base: '/', id: 'a', defaultId: 'b' }), '/a')
})

test('tabFromLocation / tabHref: hash and query modes keep the rest of the URL', () => {
  assert.equal(tabFromLocation({ mode: 'hash', base: '/', hash: '#suggestions' }), 'suggestions')
  assert.equal(tabFromLocation({ mode: 'hash', base: '/', hash: '' }), '')
  assert.equal(tabHref({ mode: 'hash', base: '/', id: 'suggestions', defaultId: 'today', search: '?r=1' }), '/?r=1#suggestions')
  assert.equal(tabHref({ mode: 'hash', base: '/', id: 'today', defaultId: 'today' }), '/')
  assert.equal(tabFromLocation({ mode: 'query', search: '?a=1&tab=b' }), 'b')
  assert.equal(tabHref({ mode: 'query', base: '/x', id: 'b', defaultId: 'a', search: '?a=1' }), '/x?a=1&tab=b')
  assert.equal(tabHref({ mode: 'query', base: '/x', id: 'a', defaultId: 'a', search: '?a=1&tab=b', hash: '#h' }), '/x?a=1#h')
})

import { nextTabId } from './pageTabs.js'

test('arrow keys wrap among the openable tabs; Left from an excluded (not listed) tab goes to the last', () => {
  const ids = ['a', 'b', 'c']
  assert.equal(nextTabId(ids, 'a', 'ArrowRight'), 'b')
  assert.equal(nextTabId(ids, 'c', 'ArrowRight'), 'a')
  assert.equal(nextTabId(ids, 'a', 'ArrowLeft'), 'c')
  assert.equal(nextTabId(ids, 'x', 'ArrowLeft'), 'c')
  assert.equal(nextTabId(ids, 'x', 'ArrowRight'), 'a')
  assert.equal(nextTabId(ids, 'b', 'Home'), 'a')
  assert.equal(nextTabId(ids, 'b', 'End'), 'c')
  assert.equal(nextTabId(ids, 'b', 'Enter'), null)
  assert.equal(nextTabId([], 'b', 'ArrowRight'), null)
})

import { tabSearch } from './pageTabs.js'

test('tabSearch drops the keys that only mean something on the tab being left and keeps scope keys', () => {
  assert.equal(tabSearch('?window=7d&client=a&sort=cost&ids=1,2&run=r1&scope=ws&range=24h', ['window', 'client', 'sort', 'ids', 'run']), '?scope=ws&range=24h')
  assert.equal(tabSearch('?window=7d', ['window']), '')
  assert.equal(tabSearch('', ['window']), '')
  assert.equal(tabSearch('?a=1', []), '?a=1')
})

test('a hash tab never rewrites an unknown fragment (an SSO landing or an anchor is not ours to remove); path tabs scroll to an anchor', async () => {
  const { readFileSync } = await import('node:fs')
  const src = readFileSync(new URL('../components/ds/PageTabs.jsx', import.meta.url), 'utf8')
  assert.match(src, /mode !== 'hash' && requested && open\.id/)
  assert.match(src, /scrollIntoView/)
})
