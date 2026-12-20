// The Debug setup switch card renders every state: admin off (form with the typed word, dropdowns for the fixed sets, Turn on disabled), admin on
// (Turn off, no form), a viewer (read-only note, no controls), locked by the environment, no writable database, loading. Tokens only (no raw colours).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync, readFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('every state of the switch card', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-dbgsw-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import DebugSwitch from ${P('components', 'ds', 'DebugSwitch.jsx')}
import { useStore } from ${P('store.js')}
const set = role => Object.assign(useStore.getState(), { user: { role }, permissions: role === 'admin' ? ['read', 'config'] : ['read'] })
const limits = { confirm: 'DEBUG', minutes: [15, 60, 240], default_minutes: 60, min_timeout_s: 5, max_timeout_s: 3600, max_paused: 64, on_timeout: ['reject', 'release'] }
const off = { switch: { available: true, state: 'off', locked: false, limits } }
const on = { switch: { available: true, state: 'on', locked: false, by: 'alice', until: Date.now() / 1000 + 1800, settings: { timeout_s: 30, on_timeout: 'release', max_paused: 3 }, limits } }
const locked = { switch: { available: true, state: 'env_on', locked: true, locked_reason: 'CC_PROXY_DEBUG is set in the environment of the proxy and this dashboard, so it decides; remove it there to switch from here.', limits } }
const nodb = { switch: { available: false, reason: 'The switch is stored in the database, and this dashboard has no writable database.', state: 'off', locked: false, limits } }
const R = (role, data, loading) => { set(role); return renderToString(<DebugSwitch data={data} loading={!!loading} onChanged={() => {}} />) }
console.log('@@' + JSON.stringify({
  adminOff: R('admin', off), adminOn: R('admin', on), viewerOff: R('viewer', off), viewerOn: R('viewer', on),
  locked: R('admin', locked), nodb: R('admin', nodb), loading: R('admin', null, true), old: R('admin', {}),
}))
`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error', loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')], plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }] })
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find(l => l.startsWith('@@')).slice(2).replace(/<!-- -->/g, ''))
    // admin, off: the form, dropdowns for the fixed sets, the typed word, Turn on disabled until it is typed
    assert.match(h.adminOff, /data-switch-state="off"/)
    assert.match(h.adminOff, /data-testid="switch-form"/)
    assert.match(h.adminOff, /<select[^>]*aria-label="Turn off automatically after"/)
    assert.match(h.adminOff, /<option value="15">15 minutes<\/option><option value="60" selected="">1 hour<\/option><option value="240">4 hours<\/option>/)
    assert.match(h.adminOff, /<select[^>]*aria-label="Action at the timer"/)
    assert.match(h.adminOff, /Type DEBUG to confirm/)
    assert.match(h.adminOff, /data-testid="switch-on"[^>]*disabled|disabled=""[^>]*data-testid="switch-on"/)
    assert.doesNotMatch(h.adminOff, /data-testid="switch-off"/)
    // admin, on: Turn off, no form, who and when
    assert.match(h.adminOn, /data-switch-state="on"/)
    assert.match(h.adminOn, /data-testid="switch-off"/)
    assert.match(h.adminOn, /by alice/)
    assert.doesNotMatch(h.adminOn, /data-testid="switch-form"/)
    assert.match(h.adminOn, /role="switch"[^>]*aria-checked="true"/)
    // a viewer: the state and the admin-only note; no controls at all
    for (const v of [h.viewerOff, h.viewerOn]) {
      assert.match(v, /Only an organisation admin can switch debug mode/)
      assert.doesNotMatch(v, /role="switch"|<select|<input|data-testid="switch-(on|off|form)"/)
    }
    // locked by the environment: says why, no controls
    assert.match(h.locked, /data-switch-state="locked"/)
    assert.match(h.locked, /CC_PROXY_DEBUG is set in the environment/)
    assert.match(h.locked, /Set by environment variable; change it there/)
    assert.doesNotMatch(h.locked, /data-testid="switch-form"|data-testid="switch-on"/)
    // no writable database: says why, no form
    assert.match(h.nodb, /data-switch-state="unavailable"/)
    assert.match(h.nodb, /no writable database/)
    assert.doesNotMatch(h.nodb, /data-testid="switch-form"/)
    // loading and an older server: a calm unknown state, no form
    assert.match(h.loading, /Checking/)
    assert.match(h.old, /data-switch-state="unknown"/)
    assert.doesNotMatch(h.old, /data-testid="switch-form"/)
    // no raw colours in the card: theme tokens and shared classes only
    assert.doesNotMatch(readFileSync(join(DASH, 'src', 'components', 'ds', 'DebugSwitch.jsx'), 'utf8'), /#[0-9a-fA-F]{3,8}\b|rgb\(|text-white|bg-white|text-gray-/)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
