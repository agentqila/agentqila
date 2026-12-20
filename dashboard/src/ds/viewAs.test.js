// View as: the pure helpers, the header on every request (scopeState), and a render of the banner, the role chooser and the
// "why no switcher" note (light and dark both come from the dashboard's own tokens; nothing here is colour-only).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { bannerText, canViewAs, minutesLeft, expired, roleChoices, whyNoSwitcher, setViewAsSession, getViewAs, storedViewAs } from './viewAs.js'
import { createScopeController, scopedFetch, VIEW_AS_HEADER } from '../scopeState.js'

const options = {
  ok: true, levels: ['org', 'department', 'workspace'], collapsed: false, served: true,
  departments: [{ id: 'dep_e', name: 'Engineering', workspaces: ['ws_a'] }],
  workspaces: [{ id: 'ws_a', name: 'Platform', department_id: 'dep_e' }],
}
const mem = () => { const m = new Map(); return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k) } }

test('banner text, minutes left and expiry', () => {
  assert.equal(bannerText({ label: 'Department admin of Engineering' }), 'Viewing as Department admin of Engineering, read-only.')
  assert.equal(bannerText(null), '')
  const now = Date.parse('2026-11-23T10:00:00Z')
  assert.equal(minutesLeft('2026-11-23T10:30:00Z', now), 30)
  assert.equal(minutesLeft('2026-11-23T10:00:10Z', now), 1)
  assert.equal(minutesLeft('2026-11-23T09:00:00Z', now), 0)
  assert.equal(minutesLeft('', now), null)
  assert.equal(expired({ expires_at: '2026-11-23T09:59:59Z' }, now), true)
  assert.equal(expired({ expires_at: '2026-11-23T10:30:00Z' }, now), false)
})

test('who may preview, and the one-line reason when not', () => {
  assert.equal(canViewAs({ mode: 'shared', role: 'admin' }).ok, true)
  assert.match(canViewAs({ mode: 'local', role: 'admin' }).reason, /shared install/)
  assert.match(canViewAs({ mode: 'shared', role: 'viewer' }).reason, /organization admins/)
  assert.equal(canViewAs(null).ok, false)
})

test('why there is no switcher: single-user install, plain member, and silence otherwise', () => {
  assert.equal(whyNoSwitcher({ ctx: { mode: 'local' }, options: null }), 'Single-user install: levels do not apply.')
  assert.equal(whyNoSwitcher({ ctx: { mode: 'shared' }, options: { ok: true, levels: ['workspace'], collapsed: true } }), 'You see your own workspace.')
  assert.equal(whyNoSwitcher({ ctx: { mode: 'shared' }, options: { ok: true, levels: ['workspace', 'user'], collapsed: false } }), 'You see your own workspace.')
  assert.equal(whyNoSwitcher({ ctx: { mode: 'shared' }, options }), '', 'the switcher is drawn: nothing to explain')
  assert.equal(whyNoSwitcher({ ctx: { mode: 'shared' }, options: null, state: 'loading' }), '')
  // an org admin on a page the server does not roll up has several levels: no false "own workspace" claim
  assert.equal(whyNoSwitcher({ ctx: { mode: 'shared' }, options: { ...options, served: false } }), '')
})

test('the role choices: the organization, each department, each workspace as admin and as member', () => {
  const c = roleChoices(options)
  assert.deepEqual(c.map(x => x.id), ['org', 'department:dep_e', 'workspace_admin:ws_a', 'member:ws_a'])
  assert.deepEqual(c[1].target, { kind: 'department', department: 'dep_e' })
  assert.equal(c[1].label, 'Department admin of Engineering')
  assert.equal(c[3].label, 'Plain member of Platform')
  assert.equal(roleChoices(null).length, 1)
  assert.equal(c[0].label, 'Organization admin', 'no name yet: the role label')
  assert.equal(roleChoices(options, 'Organization')[0].label, 'Organization admin', 'the seed placeholder is not a name')
  assert.equal(roleChoices(options, ' Acme ')[0].label, 'Organization admin of Acme')
  assert.equal(roleChoices(options, 'Acme')[0].id, 'org')
})

test('the session is kept in the tab and cleared with null', () => {
  const st = mem()
  setViewAsSession({ session: 'va_abc12345', label: 'Member of Platform', target: { kind: 'member' }, expires_at: 'x' }, st)
  assert.equal(getViewAs().session, 'va_abc12345')
  assert.equal(storedViewAs(st).label, 'Member of Platform')
  setViewAsSession(null, st)
  assert.equal(getViewAs(), null)
  assert.equal(storedViewAs(st), null)
  assert.equal(storedViewAs({ getItem: () => { throw new Error('blocked') } }), null, 'blocked storage is not an error')
})

test('the view-as header goes out on every request, reads and writes, and ending it stops it', async () => {
  const ctrl = createScopeController()
  const seen = []
  const fake = async (url, o) => { seen.push({ url, headers: o.headers, method: o.method }); return { ok: true } }
  await scopedFetch(ctrl, fake, '/api/other')
  assert.equal(seen[0].headers[VIEW_AS_HEADER], undefined, 'no preview: the headers are exactly what they were')
  assert.equal(ctrl.changeViewAs('not a session'), false, 'a malformed id is never sent')
  const e0 = ctrl.epoch
  assert.equal(ctrl.changeViewAs('va_abcdefgh12345678'), true)
  assert.equal(ctrl.epoch, e0 + 1, 'starting aborts in-flight reads and bumps the epoch')
  await scopedFetch(ctrl, fake, '/api/runs')
  await scopedFetch(ctrl, fake, '/api/privacy-mode', { method: 'PUT' })
  assert.deepEqual(seen.slice(1).map(s => s.headers[VIEW_AS_HEADER]), ['va_abcdefgh12345678', 'va_abcdefgh12345678'])
  ctrl.changeLevel('department', 'dep_e')
  ctrl.changeViewAs('')
  assert.equal(ctrl.level, '', 'the level chosen under a preview does not leak out of it')
  await scopedFetch(ctrl, fake, '/api/runs')
  assert.equal(seen[3].headers[VIEW_AS_HEADER], undefined)
})

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('render: banner with Exit, the chooser, the disabled reason on a single-user install, the note', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-viewas-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { ViewAsBannerView, ViewAsMenu, LevelNote } from ${P('components', 'ds', 'ViewAs.jsx')}
const options = ${JSON.stringify(options)}
const out = {}
out.banner = renderToString(<ViewAsBannerView session={{ session: 'va_x', label: 'Department admin of Engineering' }} minutes={29} onExit={() => {}} />)
out.none = renderToString(<ViewAsBannerView session={null} minutes={null} onExit={() => {}} />)
out.menuAdmin = renderToString(<ViewAsMenu options={options} ctx={{ mode: 'shared', role: 'admin' }} />)
out.menuLocal = renderToString(<ViewAsMenu options={options} ctx={{ mode: 'local', role: 'admin' }} />)
out.noteLocal = renderToString(<LevelNote options={null} state="ready" ctx={{ mode: 'local', role: 'admin' }} />)
out.noteMember = renderToString(<LevelNote options={{ ok: true, levels: ['workspace'], collapsed: true }} state="ready" ctx={{ mode: 'shared', role: 'operator' }} />)
out.noteDrawn = renderToString(<LevelNote options={options} state="ready" ctx={{ mode: 'shared', role: 'admin' }} />)
console.log('@@' + JSON.stringify(out))
`)
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.sessionStorage = global.localStorage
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
    assert.ok(h.banner.includes('role="status"') && h.banner.includes('data-testid="view-as-banner"'), 'a live region a screen reader announces')
    assert.match(text(h.banner), /Viewing as Department admin of Engineering, read-only\./)
    assert.match(text(h.banner), /Ends in 29 min/)
    assert.ok(/<button[^>]*data-testid="view-as-exit"[^>]*>Exit<\/button>/.test(h.banner) || /Exit<\/button>/.test(h.banner))
    assert.equal(h.none, '')
    assert.ok(/<button[^>]*data-testid="view-as-open"/.test(h.menuAdmin) && !/disabled=""/.test(h.menuAdmin), 'an org admin on a shared install: enabled')
    assert.ok(/<button[^>]*disabled=""[^>]*data-testid="view-as-open"|<button[^>]*data-testid="view-as-open"[^>]*disabled=""/.test(h.menuLocal), 'single-user: disabled, not hidden')
    assert.match(text(h.menuLocal), /View as needs a shared install/)
    assert.ok(h.menuLocal.includes('aria-describedby="view-as-reason"'), 'the reason is tied to the button')
    assert.match(text(h.noteLocal), /Single-user install: levels do not apply\./)
    assert.match(text(h.noteMember), /You see your own workspace\./)
    assert.equal(h.noteDrawn, '')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
