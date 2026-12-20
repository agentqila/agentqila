import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'

// Every screen opens with the standard PageFrame card: a workspace hub passes its <h1> to PageTabs (`heading=`), a page draws PageFrame.
const SRC = new URL('../', import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1')
const read = (p) => readFileSync(join(SRC, p), 'utf8')

test('every workspace hub gives PageTabs a literal <h1> heading, so the screen opens with the standard card', () => {
  const hubs = readdirSync(join(SRC, 'pages/hubs')).filter(f => f.endsWith('Hub.jsx'))
  assert.ok(hubs.length >= 9)
  for (const f of hubs) assert.match(read(`pages/hubs/${f}`), /<PageTabs[^]*?heading=\{<h1 /, `${f} has no heading on PageTabs`)
})

test('pages that draw their own screen use PageFrame, not a bare heading or PageHead', () => {
  for (const f of ['pages/scoped/ScopedOverview.jsx', 'pages/scoped/ScopedCompliance.jsx', 'pages/scoped/ScopedFinSecOps.jsx',
    'pages/run/ProvenancePage.jsx', 'pages/run/ReplayPage.jsx', 'pages/run/RunExecution.jsx', 'pages/run/IncidentPage.jsx',
    'pages/workspace/Monitor.jsx', 'pages/LocalControlTower.jsx']) assert.match(read(f), /<PageFrame\b/, `${f} has no PageFrame`)
  for (const f of ['pages/settings/PrivacyCustody.jsx', 'pages/settings/TelemetryMySettings.jsx', 'pages/settings/TelemetrySchema.jsx']) {
    assert.match(read(f), /<PageFrame\b/, `${f} has no PageFrame`)
    assert.doesNotMatch(read(f), /<PageHead\b/, `${f} still uses PageHead`)
  }
})
