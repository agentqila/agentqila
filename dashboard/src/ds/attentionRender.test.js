// Render test (react-dom/server over an esbuild bundle, like overviewLayout.test.js): the Needs-attention list never says
// 'No action needed.' while a source failed, keeps Done per user and workspace, the shell connection label is never
// 'Offline' alone, and the platform strip shows separate states.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync, readFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const p = (...a) => JSON.stringify(join(DASH, 'src', ...a).split(String.fromCharCode(92)).join('/'))

const ENTRY = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import NeedsAttention from ${p('components', 'ds', 'NeedsAttention.jsx')}
import LiveUpdates from ${p('components', 'ds', 'LiveUpdates.jsx')}
import PlatformStrip from ${p('components', 'ds', 'PlatformStrip.jsx')}
import DataState from ${p('components', 'ds', 'DataState.jsx')}
import { useStore } from ${p('store.js')}
import { setWorkspace } from ${p('api.js')}
import { storageKey, applyAction } from ${p('ds', 'attention.js')}
import { overviewAttention } from ${p('ds', 'overviewAttention.js')}
const R = (el) => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const NOW = Date.parse('2026-11-08T12:00:00Z')
const appr = (...ids) => ({ requests: ids.map(id => ({ id, name: 'reg-' + id, status: 'pending_review', events: [{ action: 'submitted', at: (NOW - 864e5) / 1000 }] })) })
const mk = (ids) => overviewAttention({ approvals: appr(...ids), scope: 'ws1', now: NOW })
const ok = [{ name: 'approvals', state: 'Measured' }, { name: 'guard', state: 'Measured' }]
const out = {}
// the stored state: ana in ws1 marked r1 done
const [r1] = mk(['r1'])
const seeded = {}
seeded[storageKey('ana', 'ws_one')] = JSON.stringify(applyAction({}, r1, 'done', NOW))
global.localStorage = global.window.localStorage = { getItem: (k) => (k in seeded ? seeded[k] : null), setItem() {}, removeItem() {} }
const as = (user, ws) => { useStore.setState({ user: user ? { username: user } : null }); setWorkspace(ws || null) }

out.empty = R(<NeedsAttention items={[]} sources={ok} />)
out.emptyNoSources = R(<NeedsAttention items={[]} />)
out.failed = R(<NeedsAttention items={[]} sources={[{ name: 'approvals', state: 'Unavailable' }, { name: 'guard', state: 'Unavailable' }]} />)
out.denied = R(<NeedsAttention items={[]} sources={[{ name: 'approvals', state: 'Not permitted' }, { name: 'guard', state: 'Measured' }]} />)
out.loading = R(<NeedsAttention items={[]} sources={[{ name: 'approvals', state: 'loading' }]} />)
out.failedWithItems = R(<NeedsAttention items={mk(['r2'])} sources={[{ name: 'guard', state: 'Stale' }]} />)
as('ana', 'ws_one'); out.anaWs1 = R(<NeedsAttention items={mk(['r1', 'r2'])} sources={ok} />)
as('ana', 'ws_two'); out.anaWs2 = R(<NeedsAttention items={mk(['r1', 'r2'])} sources={ok} />)
as('bob', 'ws_one'); out.bobWs1 = R(<NeedsAttention items={mk(['r1', 'r2'])} sources={ok} />)
as(null, null); out.loggedOut = R(<NeedsAttention items={mk(['r1', 'r2'])} sources={ok} />)
as('ana', 'ws_one'); out.loggedBackIn = R(<NeedsAttention items={mk(['r1', 'r2'])} sources={ok} />)
useStore.setState({ connected: true, everConnected: true }); out.liveOn = R(<LiveUpdates />)
useStore.setState({ connected: false, everConnected: true }); out.liveRe = R(<LiveUpdates />)
useStore.setState({ connected: false, everConnected: false }); out.liveOff = R(<LiveUpdates />)
useStore.setState({ connected: true, everConnected: true, sources: null }); out.strip = R(<PlatformStrip />)
out.states = ['Measured', 'Estimated', 'Partial', 'Stale', 'Unavailable', 'Not permitted'].map((s) => R(<DataState state={s} name="Proxy" />))
console.log('@@' + JSON.stringify(out))
`

let out
test('render the attention list, the connection indicator and the platform strip', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-att-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), ENTRY)
    writeFileSync(join(dir, 'run.cjs'), `global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } },
        // zustand renders its INITIAL state on the server, so the store is replaced by a plain mutable one for this test
        { name: 'fake-store', setup(b) {
          b.onResolve({ filter: /(^|\/)store(\.js)?$/ }, () => ({ path: 'store', namespace: 'fake-store' }))
          b.onLoad({ filter: /.*/, namespace: 'fake-store' }, () => ({ loader: 'js', contents: `let st = { user: null, workspaceSummary: null, scopeEpoch: 0, connected: false, everConnected: false, sources: null }
export const useStore = Object.assign((sel) => sel(st), { getState: () => st, setState: (p) => { st = { ...st, ...p } } })` }))
        } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'], maxBuffer: 1 << 26 })
    out = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2).replace(/<!-- -->/g, ''))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
  assert.ok(out.empty); if (process.env.DUMP) require('node:fs').writeFileSync(process.env.DUMP, JSON.stringify(out))
})

test('empty state: "No action needed." only when every source was read', () => {
  assert.match(out.empty, /No action needed\./)
  assert.match(out.emptyNoSources, /No action needed\./)   // a list without sources keeps its own wording
  for (const k of ['failed', 'denied', 'loading', 'failedWithItems']) assert.doesNotMatch(out[k], /No action needed/, k)
  assert.match(out.failed, /Could not check: <span>approvals [\s\S]*Unavailable[\s\S]*guard [\s\S]*Unavailable/)
  assert.match(out.failed, /data-testid="attention-could-not-check"/)
  assert.match(out.failed, /Nothing found in what could be read/)
  assert.match(out.denied, /Could not check: <span>approvals [\s\S]*Not permitted/)
  assert.match(out.loading, /Still checking: approvals/)
  assert.match(out.failedWithItems, /Could not check: <span>guard [\s\S]*Stale/)
  assert.match(out.failed, /aria-live="polite"/); assert.doesNotMatch(out.failed, /aria-live="assertive"/)
})

test('Done is per user and workspace: ana in ws1 sees only r2 open; ana in ws2 and bob in ws1 see r1 too', () => {
  const open = (html) => (html.match(/Approval pending: reg-r\d/g) || []).map(s => s.slice(-2))
  assert.deepEqual(open(out.anaWs1), ['r2'])
  assert.deepEqual(open(out.anaWs2).sort(), ['r1', 'r2'])
  assert.deepEqual(open(out.bobWs1).sort(), ['r1', 'r2'])
})

test('login / logout and workspace switches change the namespace at once', () => {
  const open = (html) => (html.match(/Approval pending: reg-r\d/g) || []).map(s => s.slice(-2))
  assert.deepEqual(open(out.loggedOut).sort(), ['r1', 'r2'])   // signed out: the 'local' namespace, not ana's
  assert.deepEqual(open(out.loggedBackIn), ['r2'])             // ana is back in ws1: her state again
})

test('connection indicator: Live updates: connected / reconnecting / disconnected, with the tooltip, never Offline', () => {
  assert.match(out.liveOn, />Live updates: connected</); assert.match(out.liveRe, />Live updates: reconnecting</); assert.match(out.liveOff, />Live updates: disconnected</)
  for (const k of ['liveOn', 'liveRe', 'liveOff']) {
    assert.doesNotMatch(out[k], /Offline/i)
    assert.match(out[k], /title="The live event stream to this page; proxy, enforcement and recording health are separate"/)
    assert.match(out[k], /aria-live="polite"/)
  }
})

test('all four shell components use the indicator and no longer print Connected / Live / Offline', () => {
  for (const f of ['AppShell.jsx', 'TopBar.jsx', 'Header.jsx', 'Sidebar.jsx']) {
    const src = readFileSync(join(DASH, 'src', 'components', f), 'utf8')
    assert.match(src, /<LiveUpdates/, f)
    assert.doesNotMatch(src, /'Offline'|'Connected'|'Live'/, f)
  }
})

test('platform strip: four named states, before any answer it says checking, and the stream state is its own', () => {
  for (const id of ['live', 'proxy', 'policy', 'recording']) assert.match(out.strip, new RegExp(`data-testid="platform-${id}"`))
  assert.match(out.strip, /aria-label="Platform status"/)
  assert.match(out.strip, /data-testid="platform-live" data-state="Measured"/)
  assert.match(out.strip, /data-testid="platform-proxy" data-state="loading"/)
  assert.doesNotMatch(out.strip, /Offline/i)
})

test('DataState renders each word with its screen-reader text', () => {
  for (const [i, w] of ['Measured', 'Estimated', 'Partial', 'Stale', 'Unavailable', 'Not permitted'].entries()) {
    assert.match(out.states[i], new RegExp(`data-state="${w}"`)); assert.match(out.states[i], new RegExp(`>${w}<`)); assert.match(out.states[i], /class="sr-only">Proxy: </)
  }
})
