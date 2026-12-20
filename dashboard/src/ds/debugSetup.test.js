import test from 'node:test'
import assert from 'node:assert/strict'
import { setupState, settingsRows, bannerFor, debugOnFrom, unknownNote, DASHBOARD_NOTE, startCommand, SHUTDOWN, ENV_VARS, PRIVILEGES, COMPARE, WARNING, TEST_REQUEST, STATUS_CHECK } from './debugSetup.js'

const on = { reachable: true, dashboard_forwards: true, debug: { enabled: true, requested: true, available: true, held: 2, timeout_s: 90, on_timeout: 'release', max_paused: 4, checkpoint_dir_custom: false, checkpoint_dir_writable: true } }
const off = { reachable: true, debug: { enabled: false, requested: false, available: true } }

test('setupState covers loading, on, off, asked-for-but-not-running, no core, unknown', () => {
  assert.equal(setupState(null).key, 'loading')
  assert.equal(setupState(on).key, 'on')
  assert.equal(setupState(off).key, 'off')
  assert.equal(setupState({ reachable: true, debug: { enabled: false, requested: true, available: true } }).key, 'requested_failed')
  assert.equal(setupState({ reachable: true, debug: { enabled: false, requested: false, available: false } }).key, 'no_core')
  assert.equal(setupState({ reachable: false, debug: null }).key, 'unknown')
  assert.match(setupState({ reachable: true, debug: null }).detail, /older/)
})
test('settingsRows only while on, and says not reported rather than guessing', () => {
  assert.deepEqual(settingsRows(off), [])
  const rows = Object.fromEntries(settingsRows(on))
  assert.equal(rows['Requests held now'], '2'); assert.equal(rows['Hold timer'], '90 s'); assert.match(rows['At the timer'], /release/)
  assert.match(rows['Checkpoint folder'], /writable/)
  const bad = Object.fromEntries(settingsRows({ reachable: true, debug: { enabled: true, checkpoint_dir_writable: false } }))
  assert.equal(bad['Hold timer'], 'not reported'); assert.match(bad['Checkpoint folder'], /NOT writable/)
})
const src = (state, held) => ({ sources: [{ id: 'proxy', state: 'ok' }, { id: 'debug', state, detail: { held } }] })
test('banner comes from the sources data, only while the debug source is on; names the held count', () => {
  assert.equal(bannerFor(src('off')), null); assert.equal(bannerFor(null), null); assert.equal(bannerFor({ sources: [] }), null)
  assert.equal(bannerFor(src('not_configured')), null)
  const b = bannerFor(src('ok', 2))
  assert.equal(b.title, 'Debug mode is ON'); assert.match(b.text, /2 requests are held/); assert.equal(b.setup, '/debug/setup')
  assert.match(bannerFor(src('ok', 1)).text, /1 request is held/)
  assert.match(bannerFor(src('ok', 0)).text, /production/)
  assert.match(bannerFor(src('ok', null)).text, /production/)
})
test('debugOnFrom: true / false from the proxy state, null while unknown or unread', () => {
  assert.equal(debugOnFrom(src('ok')), true); assert.equal(debugOnFrom(src('off')), false)
  assert.equal(debugOnFrom(src('not_configured')), null); assert.equal(debugOnFrom(null), null); assert.equal(debugOnFrom({ sources: [] }), null)
})
test('unknownNote only when the proxy did not answer, and names the fallback', () => {
  assert.equal(unknownNote(on), ''); assert.equal(unknownNote(off), ''); assert.equal(unknownNote(null), '')
  assert.match(unknownNote({ reachable: false, dashboard_forwards: true }), /unknown.*as on/)
  assert.match(unknownNote({ reachable: false, dashboard_forwards: false }), /unknown.*as off/)
  assert.doesNotMatch(DASHBOARD_NOTE, /only when its own process/)
})
test('start commands per shell carry the variables, with the folder only when given', () => {
  const ps = startCommand('powershell', { timeout: '60', onTimeout: 'release', maxPaused: '3', dir: 'D:/dbg' })
  assert.match(ps, /\$env:CC_PROXY_DEBUG = "1"/); assert.match(ps, /TIMEOUT_S = "60"/); assert.match(ps, /ON_TIMEOUT = "release"/); assert.match(ps, /CHECKPOINT_DIR = "D:\/dbg"/); assert.match(ps, /python proxy\/cc_proxy.py$/)
  const sh = startCommand('bash')
  assert.match(sh, /^export CC_PROXY_DEBUG=1\n/); assert.doesNotMatch(sh, /CHECKPOINT_DIR/); assert.match(sh, /TIMEOUT_S=120/)
  assert.match(startCommand('bash', { onTimeout: 'bogus' }), /ON_TIMEOUT=reject/)
})
test('static content names the privileges, the shutdown call, the warning, and every variable the code reads', () => {
  assert.deepEqual(PRIVILEGES.map(p => p.id), ['run.debug.list', 'run.debug.list_content', 'run.debug.control'])
  assert.match(SHUTDOWN.powershell, /__cc_shutdown\?force=1/); assert.match(SHUTDOWN.bash, /__cc_shutdown\?force=1/)
  assert.deepEqual(ENV_VARS.map(v => v.name), ['CC_PROXY_DEBUG', 'CC_PROXY_DEBUG_TIMEOUT_S', 'CC_PROXY_DEBUG_ON_TIMEOUT', 'CC_PROXY_DEBUG_MAX_PAUSED', 'CC_PROXY_DEBUG_CHECKPOINT_DIR'])
  assert.match(WARNING, /Never leave it on in production/)
  assert.ok(COMPARE.length >= 4 && COMPARE.every(r => r.debug && r.debugger))
  assert.match(TEST_REQUEST.bash, /v1\/messages/); assert.match(STATUS_CHECK.bash, /__cc_status/)
})
