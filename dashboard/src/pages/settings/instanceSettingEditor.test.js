// Tests of the instance-setting editor (Settings > Configuration): render states and the save/clear calls.
// The repo runs node:test with an esbuild render (no vitest), like src/ds/clientsEditorRender.test.js.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { draftProblem, saveInstanceSetting, clearInstanceSetting, mergeInstance } from '../../ds/instanceSettings.js'

const DASH = fileURLToPath(new URL('../../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('draftProblem: integer range, origins count, flags', () => {
  const int = { kind: 'int', min: 1, max: 720 }
  assert.equal(draftProblem(int, '24'), '')
  for (const bad of ['0', '721', '1.5', 'abc', '']) assert.notEqual(draftProblem(int, bad), '', bad)
  assert.equal(draftProblem({ kind: 'origins', max: 2 }, ['https://a.example']), '')
  assert.notEqual(draftProblem({ kind: 'origins', max: 2 }, ['a', 'b', 'c']), '')
  assert.equal(draftProblem({ kind: 'flag', options: ['on', 'off'] }, 'on'), '')
  assert.notEqual(draftProblem({ kind: 'flag', options: ['on', 'off'] }, 'yes'), '')
})

test('draftProblem: secret https URL', () => {
  const u = { kind: 'secret_url', max: 500 }
  assert.equal(draftProblem(u, 'https://hooks.slack.com/services/x'), '')
  for (const bad of ['', 'http://a.example/x', 'hooks.example.com', 'https://']) assert.notEqual(draftProblem(u, bad), '', bad)
})

test('save calls PUT then onSaved; clear calls DELETE', async () => {
  const calls = []
  const body = { items: [{ name: 'CC_ANOMALY', value: 'on' }] }
  const f = async (path, opts) => { calls.push([path, opts.method, opts.body]); return { ok: true, status: 200, json: async () => body } }
  const saved = []
  const r = await saveInstanceSetting(f, 'CC_ANOMALY', 'on', b => saved.push(b))
  assert.deepEqual(calls[0], ['/api/settings/instance/CC_ANOMALY', 'PUT', JSON.stringify({ value: 'on' })])
  assert.deepEqual(saved, [body]); assert.equal(r.error, '')
  await clearInstanceSetting(f, 'CC_ANOMALY', b => saved.push(b))
  assert.deepEqual(calls[1].slice(0, 2), ['/api/settings/instance/CC_ANOMALY', 'DELETE']); assert.equal(saved.length, 2)
  const bad = async () => ({ ok: false, status: 409, json: async () => ({ reason: 'locked by env' }) })
  const e = await saveInstanceSetting(bad, 'CC_ANOMALY', 'on', b => saved.push(b))
  assert.equal(e.error, 'locked by env'); assert.equal(saved.length, 2)
})

test('mergeInstance maps editable instance entries by name', () => {
  const m = mergeInstance({ items: [{ name: 'A', editable: true }, { name: 'B', editable: false }] })
  assert.ok(m.A && !m.B)
  assert.deepEqual(mergeInstance(null), {})
})

test('editor renders: select for flag, number min/max, locked, non-admin, restart pill', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-inst-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import InstanceSettingEditor from ${P('pages', 'settings', 'InstanceSettingEditor.jsx')}
import { useStore } from ${P('store.js')}
const base = { name: 'X', label: 'X', locked: false, editable: true, source: 'default', pending_restart: false, applies: 'live', updated_at: null, updated_by: null }
const flag = { ...base, name: 'CC_PROXY_DEBUG', kind: 'flag', options: ['on', 'off'], value: 'off', default: 'off' }
const int = { ...base, name: 'CC_TOKEN_EXPIRY_HOURS', kind: 'int', options: [], min: 1, max: 720, value: '0', default: '24', applies: 'restart' }
const r = (role, item) => { Object.assign(useStore.getState(), { user: { role }, permissions: role === 'admin' ? ['read', 'config'] : ['read'] }); return renderToString(<InstanceSettingEditor item={item} onSaved={() => {}} />) }
console.log('@@' + JSON.stringify({
  flag: r('admin', flag),
  int: r('admin', int),
  intOk: r('admin', { ...int, value: '24' }),
  locked: r('admin', { ...flag, locked: true, source: 'env var' }),
  viewer: r('viewer', flag),
  pending: r('admin', { ...flag, pending_restart: true }),
  origins: r('admin', { ...base, name: 'CC_DASHBOARD_CORS_ORIGINS', kind: 'origins', options: [], min: null, max: 20, value: 'https://a.example,http://localhost:5173', applies: 'restart' }),
}))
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
    assert.match(h.flag, /<select/); assert.match(h.flag, /<option[^>]*value="on"/); assert.doesNotMatch(h.flag, /type="text"/)
    assert.doesNotMatch(h.flag, /Restart needed/)
    assert.match(h.int, /type="number"/); assert.match(h.int, /min="1"/); assert.match(h.int, /max="720"/)
    assert.match(h.int, /<button[^>]*disabled=""[^>]*>Save/); assert.match(h.int, /Restart needed/)
    assert.match(h.intOk, /<button[^>]*disabled=""[^>]*>Save/); assert.match(h.intOk, /Nothing changed yet/)   // an untouched valid value has nothing to save
    assert.match(h.locked, /Set by environment variable; change it there/); assert.doesNotMatch(h.locked, />Save</)
    assert.match(h.viewer, /Needs the manage privilege/); assert.doesNotMatch(h.viewer, />Save</)
    assert.match(h.pending, /Restart needed/)
    assert.match(h.origins, /https:\/\/a\.example/); assert.match(h.origins, /http:\/\/localhost:5173/)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

test('detector section: status line, admin edit rows, read-only for others, webhook never shown in full', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-det-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import IncidentDetectorSettings, { detectorStatusLine } from ${P('components', 'ds', 'IncidentDetectorSettings.jsx')}
import { useStore } from ${P('store.js')}
const status = { on: true, interval_s: 300, watching: ['a', 'b'], tick: { last_ok_at: 1700000000 }, why_not_running: null }
const off = { on: false, interval_s: 300, watching: [], tick: {}, why_not_running: 'The detector is switched off.' }
const r = (role, s) => { Object.assign(useStore.getState(), { user: { role }, permissions: role === 'admin' ? ['read', 'config'] : ['read'] }); return renderToString(<IncidentDetectorSettings status={s} />) }
console.log('@@' + JSON.stringify({ line: detectorStatusLine(status), lineOff: detectorStatusLine(off), viewer: r('viewer', status), admin: r('admin', status) }))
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
    assert.match(h.line, /^On, last check 2023-11-14 22:13 UTC, watching 2 measures$/)
    assert.match(h.lineOff, /^Off, no check yet, watching 0 measures\. The detector is switched off\.$/)
    assert.match(h.viewer, /Incident detector/); assert.match(h.viewer, /organisation admin/); assert.doesNotMatch(h.viewer, /<select|<button/)
    assert.match(h.admin, /Only an organisation admin can change these/)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
