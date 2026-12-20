import test from 'node:test'
import assert from 'node:assert/strict'
import { excludedMap, isExcluded, capabilityForPath, navItemAllowed, excludedText, EXCLUDED_LABEL, refreshCapabilities } from './capability.js'
import { NAV, NAV_LEGACY } from '../shell.js'

test('zero config: nothing is excluded and every nav entry shows', async () => {
  const map = excludedMap({ excluded: [] })
  assert.deepEqual(map, {})
  for (const area of Object.values(NAV)) for (const s of area) for (const i of s.items) assert.ok(navItemAllowed(i, map), i.to)
  assert.deepEqual(excludedMap(null), {})
  assert.deepEqual(excludedMap({ excluded: 'x' }), {})
})

test('an excluded capability hides its nav entry and only that one', () => {
  const map = excludedMap({ excluded: [{ id: 'ui:incidents', level: 'org', rule: 'exclude' }, { id: 'ui:approvals', level: 'install' }] })
  const hidden = []
  // per-entry gating is asserted on the legacy sidebar (one page per entry); the consolidated one follows the merged-page rule below
  for (const s of NAV_LEGACY.dashboard) for (const i of s.items) if (!navItemAllowed(i, map)) hidden.push(i.to)
  // Incidents is a merged page now: with only its Open tab excluded, Feed and Flagged agent keep the entry (hubTabs.js)
  assert.deepEqual(hidden.sort(), ['/approvals'])
  const all = excludedMap({ excluded: [{ id: 'ui:incidents' }, { id: 'feature:anomaly-detector' }] })
  assert.equal(navItemAllowed({ to: '/incidents' }, all), false)
  assert.equal(excludedText(map, 'ui:incidents'), `${EXCLUDED_LABEL} (org level).`)
  assert.ok(isExcluded(map, 'ui:approvals') && !isExcluded(map, 'ui:sources'))
})

test('paths map to their capability, prefix-wise', () => {
  assert.equal(capabilityForPath('/debug/setup'), 'ui:debug-setup')
  assert.equal(capabilityForPath('/debug'), '')
  assert.equal(capabilityForPath('/incidents/abc'), 'ui:incidents')
  assert.equal(capabilityForPath('/incidentsx'), '')
  assert.equal(capabilityForPath('/anomalies'), 'feature:anomaly-detector')
  assert.equal(capabilityForPath('/runs'), '')
})

test('a failed read excludes nothing', async () => {
  await refreshCapabilities(async () => { throw new Error('500') })
  await refreshCapabilities(async () => ({ excluded: [{ id: 'ui:sources', level: 'workspace' }] }))
})

test('the Feed and Flagged agent tabs are gated by the anomaly detector, the Open tab and the detail route by ui:incidents', () => {
  assert.equal(capabilityForPath('/incidents/feed'), 'feature:anomaly-detector')
  assert.equal(capabilityForPath('/w/ws/incidents/agent'.replace('/w/ws', '')), 'feature:anomaly-detector')
  assert.equal(capabilityForPath('/incidents'), 'ui:incidents')
  assert.equal(capabilityForPath('/incidents/review'), 'ui:incidents')
})

test('the consolidated sidebar: a page leaves it only when every one of its tabs is excluded', () => {
  const entries = NAV.dashboard.flatMap(s => s.items)
  const hiddenBy = (...ids) => entries.filter(i => !navItemAllowed(i, excludedMap({ excluded: ids.map(id => ({ id })) }))).map(i => i.to)
  // Applications has no sidebar entry (it is a tab of Workspaces in Admin). Connect an agent is a row again (every role): it leaves only when
  // every one of its tabs is excluded, like any other hub (hubTabs.test.js gates the page itself)
  assert.deepEqual(hiddenBy('ui:approvals', 'ui:sources', 'ui:topology', 'ui:budget'), [])
  assert.deepEqual(hiddenBy('ui:connect', 'ui:sources', 'ui:playground'), ['/connect'])
  assert.deepEqual(hiddenBy('ui:budget', 'ui:compression', 'ui:analytics', 'ui:finsecops'), ['/cost'])
  assert.deepEqual(hiddenBy('ui:guard', 'ui:security', 'ui:alerts', 'ui:tool-decisions', 'ui:attachments', 'ui:approvals'), ['/guard'])
})
