import test from 'node:test'
import assert from 'node:assert/strict'
import { qualityTabAction } from './qualityStory.js'
import { pageWhy } from './pageWhy.js'

const TABS = ['overview', 'dashboard', 'checks', 'reliability', 'setups', 'runs', 'datasets']
const OFFLINE = ['overview', 'setups', 'runs', 'datasets']   // these tabs moved to the Offline evaluation page

test('every Quality tab has a Why and exactly one action; write actions name their privilege', () => {
  for (const t of TABS) {
    const a = qualityTabAction(t, {})
    assert.ok(a && a.action.label && a.action.to, t)
    assert.ok(pageWhy(OFFLINE.includes(t) ? `/offline-eval/${t}` : `/quality/${t}`), `why for ${t}`)
    assert.ok(!a.action.to.startsWith('/quality/') || !OFFLINE.some((o) => a.action.to === `/quality/${o}`), `${t} action points at the old Quality tab`)
  }
  assert.deepEqual(qualityTabAction('setups', { role: 'viewer' }), { action: { label: 'Promote the winning setup', to: '/settings/configuration' }, allowed: false, perm: 'config (admin)' })
  assert.equal(qualityTabAction('setups', { role: 'admin' }).allowed, true)
  assert.equal(qualityTabAction('datasets', { role: 'viewer' }).perm, 'write')
  assert.equal(qualityTabAction('datasets', { role: 'editor' }).allowed, true)
  assert.equal(qualityTabAction('dashboard', { role: 'viewer' }).allowed, true)
  assert.equal(qualityTabAction('nope', {}), null)
})
