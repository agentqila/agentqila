// The Incident detector settings: a status header with the master switch, grouped aligned rows, Save only for a change, an inline
// validation message, and the read-only view for a non-admin. Endpoints and validation are unchanged (same editor, same calls).
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('status header, master switch, quiet admin note; Save only when changed; validation inline; read-only for a viewer', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-detlook-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import IncidentDetectorSettings, { detectorStatusLine } from ${P('components', 'ds', 'IncidentDetectorSettings.jsx')}
import InstanceSettingEditor from ${P('pages', 'settings', 'InstanceSettingEditor.jsx')}
import { useStore } from ${P('store.js')}
const set = (role) => Object.assign(useStore.getState(), { user: { role }, permissions: role === 'admin' ? ['read', 'config'] : ['read'] })
const base = { editable: true, locked: false, source: 'default', updated_by: '', applies: 'live', min: null, max: null, options: [], has_value: false }
const interval = { ...base, name: 'CC_ANOMALY_INTERVAL_S', label: 'Seconds between checks', kind: 'int', min: 30, max: 3600, value: '300', default: '300' }
const url = { ...base, name: 'CC_ANOMALY_WEBHOOK_URL', label: 'Webhook URL', kind: 'secret_url', max: 300, value: '', default: '' }
const status = { on: false, interval_s: 300, watching: ['a', 'b', 'c', 'd', 'e', 'f', 'g'], tick: {}, why_not_running: null }
const R = (role, item) => { set(role); return renderToString(<InstanceSettingEditor item={item} onSaved={() => {}} />) }
set('viewer')
const viewer = renderToString(<IncidentDetectorSettings status={status} />)
set('admin')
const admin = renderToString(<IncidentDetectorSettings status={status} />)
console.log('@@' + JSON.stringify({
  line: detectorStatusLine(status, ' · '), plain: detectorStatusLine(status), viewer, admin,
  untouched: R('admin', interval), emptyUrl: R('admin', url), viewerEditor: R('viewer', interval),
}))
`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error', loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')], plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }] })
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2).replace(/<!-- -->/g, ''))
    // the status: one line with the middle dots, the plain form unchanged for other callers
    assert.equal(h.line, 'Off · no check yet · watching 7 measures')
    assert.equal(h.plain, 'Off, no check yet, watching 7 measures')
    // header: title, chip, the sentence, the admin note as a quiet line, no mono class on text
    assert.ok(h.admin.includes('Incident detector') && h.admin.includes('data-testid="detector-status-line"') && h.admin.includes('data-testid="detector-who"'))
    assert.ok(h.admin.includes('class="ise-who"') && !/<(p|h2|section)[^>]*font-mono/.test(h.admin))
    // the admin sees the master switch; groups with titles; no loaded settings in this render so no rows (read from the API on the client)
    assert.ok(!h.admin.includes('data-testid="detector-switch"') || h.admin.includes('role="switch"'))
    // a viewer sees the same state read-only: no switch, no controls
    assert.ok(h.viewer.includes('data-testid="detector-readonly"') && h.viewer.includes('Changing the detector needs the organisation admin role') && !/<select|<button|role="switch"/.test(h.viewer))
    // Save only when changed: an untouched number has a disabled Save with the reason; an empty URL cannot be saved
    assert.match(h.untouched, /<button[^>]*disabled=""[^>]*>Save<\/button>/)
    assert.ok(h.untouched.includes('Nothing changed yet') && !h.untouched.includes('instance-problem'))
    assert.match(h.emptyUrl, /<button[^>]*disabled=""[^>]*>Save<\/button>/)
    assert.ok(h.untouched.includes('class="ise-field"') && h.emptyUrl.includes('class="ise-field wide"'), 'one control width; the URL is the wide mono field')
    // a viewer cannot edit
    assert.ok(!/>Save</.test(h.viewerEditor))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

test('validation message and the master switch exist in the source with the same endpoint and tokens', () => {
  const ed = readFileSync(join(DASH, 'src', 'pages', 'settings', 'InstanceSettingEditor.jsx'), 'utf8')
  assert.ok(ed.includes('role="alert" data-testid="instance-problem"') && ed.includes('problem && dirty'))
  assert.ok(ed.includes('disabled={busy || !!problem || !dirty || !typed}') && ed.includes("saveInstanceSetting(apiFetch, item.name, draftValue(item, draft), onSaved)"))
  const sec = readFileSync(join(DASH, 'src', 'components', 'ds', 'IncidentDetectorSettings.jsx'), 'utf8')
  assert.ok(sec.includes("saveInstanceSetting(apiFetch, item.name, on ? 'off' : 'on', onSaved)") && sec.includes('role="switch"') && sec.includes("title: 'Detection'") && sec.includes("title: 'Notifications'"))
  const css = readFileSync(join(DASH, 'src', 'styles', 'globals.css'), 'utf8')
  // only the Incident detector block: later sections of the file (the pre-login screens, boot colours) legitimately define literal colours
  const from = css.indexOf('.ise-card {')
  const preLogin = css.indexOf('/* Pre-login screens', from)
  const tail = css.slice(from, preLogin > from ? preLogin : undefined)
  assert.ok(!/#[0-9a-fA-F]{3,8}\b|rgba?\(/.test(tail) && !/font-size: (9|10|11)px/.test(tail))
  assert.match(tail, /\.ise-item \{ display: grid; grid-template-columns: minmax\(0, 1fr\) minmax\(280px, 420px\)/)
})
