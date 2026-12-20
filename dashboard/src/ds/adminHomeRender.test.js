// Server-rendered states of the Admin console home guide ("How it fits together"), the run chip, and the Incident detector page.
// Same esbuild render as src/pages/settings/instanceSettingEditor.test.js.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('render: the guide with steps, states, dependencies; its empty states; the run chip; the detector page', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-home-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { ConsoleHomeView } from ${P('pages', 'account', 'ConsoleHome.jsx')}
import RunChip from ${P('components', 'ds', 'RunChip.jsx')}
import { IncidentDetectorPageView } from ${P('pages', 'settings', 'IncidentDetectorPage.jsx')}
import { accountNav } from ${P('shell.js')}
const FLOW = { ok: true, steps: [
  { n: 1, id: 'people', short: 'People', icon: 'US', title: 'People', unlocks: 'Someone can sign in.', pages: ['users', 'groups'], signal: null },
  { n: 6, id: 'review', short: 'Review', icon: 'TD', title: 'Evaluation and the incident detector', unlocks: 'Incidents open.', pages: ['incident-detector'], signal: 'incidents' }],
  pages: [{ page: 'users', step: 'people', depends_on: [], feeds: [{ label: 'Groups', page: 'groups', path: null }], why: 'Access is about people.' },
    { page: 'incident-detector', step: 'review', depends_on: [{ label: 'Integrations', page: 'integrations', path: null }], feeds: [{ label: 'Incidents', page: null, path: '/incidents' }], why: 'Opens incidents.' }] }
const nodes = { incidents: { id: 'incidents', status: 'off' } }
const R = (el) => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const out = {
  full: R(<ConsoleHomeView sections={accountNav} flow={FLOW} mapNodes={nodes} />),
  loading: R(<ConsoleHomeView sections={accountNav} flow={null} loading />),
  none: R(<ConsoleHomeView sections={accountNav} flow={null} />),
  noRows: R(<ConsoleHomeView sections={[]} flow={FLOW} />),
  chip: R(<RunChip runId="aaaaaaaa-1111" />),
  noChip: R(<RunChip runId={null} />),
  page: R(<IncidentDetectorPageView status={{ on: false, interval_s: 300, watching: [], tick: {}, why_not_running: 'The detector is switched off.' }} />),
}
console.log('@@' + JSON.stringify(out))
`)
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split(String.fromCharCode(10)).find(l => l.startsWith('@@')).slice(2))
    // the guide: numbered steps, what each unlocks, the page links of the viewer's own nav, Needs and Feeds lines, the diagram
    assert.match(h.full, /data-testid="admin-guide"/); assert.match(h.full, /How it fits together/)
    assert.match(h.full, /data-testid="admin-step-people"/); assert.match(h.full, /Someone can sign in\./)
    assert.match(h.full, /href="\/account\/users"/); assert.match(h.full, /href="\/account\/incident-detector"/)
    // ONE line of chips (a short label each, never a truncated title), one open panel: the first step not done
    assert.match(h.full, /data-testid="admin-guide-stepper"/); assert.match(h.full, /data-testid="admin-guide-chip-people"/); assert.match(h.full, /data-testid="admin-guide-chip-review"/)
    assert.match(h.full, /data-layout="vertical"/); assert.match(h.full, /md:flex-row/, 'side by side from md up, stacked below'); assert.match(h.full, /aria-current="step"/, 'the selected step is aria-current')
    assert.ok(h.full.indexOf('admin-guide-steps') < h.full.indexOf('admin-guide-panel'), 'steps before the detail')
    assert.equal((h.full.match(/data-testid="admin-guide-panel"/g) || []).length, 1, 'a single detail panel')
    assert.doesNotMatch(h.full, /admin-guide-diagram/); assert.doesNotMatch(h.full, /Evaluation and the incident detector<\/h3>/, 'the closed step is not drawn as a card')
    assert.match(h.full, /Needs: <\/span>.*nothing first/s, 'the open panel has Needs and Feeds'); assert.match(h.full, /href="\/account\/groups"/, 'a feed the viewer has is a link')
    assert.match(h.full, /aria-label="Step 6: Evaluation and the incident detector\. Not done\. Unlocks: Incidents open\. Pages: Incident detector\."/, 'the chip names title, state, unlock and pages')
    assert.match(h.full, /aria-label="Step 1: People\./); assert.match(h.full, /role="tooltip"/); assert.match(h.full, /aria-expanded="true"/)
    assert.match(h.full, /Not done/, 'the state read from the System map node')
    assert.match(h.full, /data-testid="admin-group-platform"/, 'the groups of the sidebar still follow the guide')
    // empty states: the guide says so, the groups stay
    assert.match(h.loading, /Loading the guide/); assert.match(h.none, /data-testid="admin-guide-empty"/); assert.match(h.none, /data-testid="admin-group-people"/)
    assert.match(h.noRows, /data-testid="admin-guide-empty"/); assert.doesNotMatch(h.noRows, /admin-step-/)
    // the run chip: a link with an accessible name; no run id: nothing
    assert.match(h.chip, /href="\/runs\/aaaaaaaa-1111"/); assert.match(h.chip, /aria-label="Open run aaaaaaaa-1111"/); assert.match(h.chip, /data-testid="run-chip"/)
    assert.equal(h.noChip, '')
    // the detector page: its title, the state and the way back to the incidents
    assert.match(h.page, /data-testid="incident-detector-page"/); assert.match(h.page, /Incident detector/); assert.match(h.page, /href="\/incidents"/)
    assert.match(h.page, /The detector is switched off/)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
