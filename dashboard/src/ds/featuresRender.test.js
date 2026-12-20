// Account > Features: the pure helpers and a server render of rows (editable, locked, linked, unavailable).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { appliesLine, changeLine, effectLine, groupFeatures, stateOf } from './features.js'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

const setting = (over = {}) => ({ name: 'CC_ANOMALY', label: 'Incident detector', kind: 'flag', options: ['on', 'off'], value: 'off', source: 'default',
  locked: false, applies: 'live', pending_restart: false, env_role: 'ceiling', ...over })
const editable = (over = {}) => ({ id: 'incident_detector', group: 'Monitoring', title: 'Incident detector', on: 'Watches runs.', off: 'Nothing opened.', cost: 'A periodic check.',
  available: true, editable: true, setting: setting(), state: 'off', source: 'default', locked: false, applies: 'live', pending_restart: false,
  env_set: false, env_role: 'ceiling', env_note: 'The environment variable CC_ANOMALY is a ceiling.', changed_by: null, changed_at: null, ...over })
const linked = (over = {}) => ({ id: 'capmesh_registry', group: 'Registries', title: 'CapMesh registry', on: 'Follows a registry.', off: 'Nothing synced.', cost: 'A worker polls.',
  available: true, editable: false, setting: null, state: 'on', link: '/account/capabilities', changed_by: null, changed_at: null, env_note: null, ...over })

test('helpers: grouping keeps order, state words never guess, change and apply lines', () => {
  const g = groupFeatures([editable(), editable({ id: 'b' }), linked()])
  assert.deepEqual(g.map(x => [x.name, x.rows.length]), [['Monitoring', 2], ['Registries', 1]])
  assert.deepEqual(stateOf(linked({ state: null })), { text: 'Managed on its page', tone: 'plain' })
  assert.equal(stateOf(linked({ available: false })).text, 'Not in this install')
  assert.equal(stateOf(editable({ state: 'on' })).text, 'On')
  assert.equal(stateOf(editable({ state: 'content' })).text, 'content')
  assert.match(changeLine(editable({ changed_by: 'ana', changed_at: '2026-11-19T10:00:00Z' })), /ana on 2026-11-19/)
  assert.match(changeLine(editable()), /Never changed here/)
  assert.match(changeLine(linked()), /Audit/)
  assert.equal(appliesLine(editable()), 'Takes effect at once')
  assert.match(appliesLine(editable({ applies: 'restart' })), /after a restart/)
  assert.match(appliesLine(editable({ applies: 'restart', pending_restart: true })), /Saved/)
  assert.equal(appliesLine(linked()), '')
  assert.equal(effectLine(editable({ state: 'on' })), 'Watches runs.')
  assert.equal(effectLine(editable({ state: 'off' })), 'Nothing opened.')
})

test('render: editable row has a dropdown, locked row names the variable, linked row links, unavailable row has no control', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-features-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { useStore } from ${P('store.js')}
import { FeatureRow } from ${P('pages', 'account', 'Features.jsx')}
Object.assign(useStore.getState(), { user: { username: 'admin', role: 'admin' }, catalogContext: { mode: 'local', role: 'admin', workspace_ui: true } })
const R = row => renderToString(<MemoryRouter><FeatureRow row={row} onSaved={() => {}} /></MemoryRouter>)
const rows = JSON.parse(${JSON.stringify(JSON.stringify({
      ed: editable({ changed_by: 'ana', changed_at: '2026-11-19T10:00:00Z', state: 'on', source: 'ui' }),
      locked: editable({ locked: true, env_set: true, source: 'env var', state: 'off', setting: setting({ locked: true, source: 'env var' }), env_note: 'Locked: the environment variable CC_ANOMALY is the installation ceiling and says off.' }),
      restart: editable({ id: 'local_workspaces', applies: 'restart', setting: setting({ applies: 'restart', name: 'CC_LOCAL_WORKSPACES' }) }),
      link: linked(), unavailable: linked({ available: false, state: null, detail: 'Needs a shared (hosted) install.' }) }))})
const out = {}
for (const k of Object.keys(rows)) out[k] = R(rows[k])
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
    const h = JSON.parse(raw.split('\n').find(l => l.startsWith('@@')).slice(2))
    const text = html => html.replace(/<!-- -->/g, '').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim()
    assert.match(h.ed, /<select/)
    assert.match(text(h.ed), /Last changed by ana on 2026-11-19/)
    assert.match(text(h.ed), /Takes effect at once/)
    assert.match(text(h.ed), /Cost A periodic check\./)
    assert.doesNotMatch(h.locked, /<select/)
    assert.match(text(h.locked), /Locked by environment/)
    assert.match(text(h.locked), /CC_ANOMALY is the installation ceiling/)
    assert.match(text(h.restart), /Needs a restart/)
    assert.match(h.link, /href="\/account\/capabilities"/)
    assert.doesNotMatch(h.link, /<select/)
    assert.match(text(h.unavailable), /Not in this install/)
    assert.match(text(h.unavailable), /shared \(hosted\) install/)
    assert.doesNotMatch(h.unavailable, /href=/)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
