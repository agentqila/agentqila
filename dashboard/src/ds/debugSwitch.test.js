import test from 'node:test'
import assert from 'node:assert/strict'
import { switchState, onBody, OFF_BODY, confirmed, minutesLabel, minutesLeft, sendSwitch, SWITCH_URL, clock } from './debugSwitch.js'
import { setupState, ENV_VARS } from './debugSetup.js'

const limits = { confirm: 'DEBUG', minutes: [15, 60, 240], default_minutes: 60, min_timeout_s: 5, max_timeout_s: 3600, max_paused: 64, on_timeout: ['reject', 'release'] }
const NOW = Date.UTC(2026, 10, 27, 12, 0, 0)

test('switchState: unknown, locked by the environment, unavailable, on with the expiry and who, expired, off', () => {
  assert.equal(switchState(null).key, 'unknown')
  const locked = switchState({ locked: true, state: 'env_on', locked_reason: 'CC_PROXY_DEBUG is set in the environment' })
  assert.equal(locked.key, 'locked'); assert.equal(locked.canSwitch, false); assert.match(locked.detail, /CC_PROXY_DEBUG/)
  const none = switchState({ available: false, reason: 'no writable database', state: 'off' })
  assert.equal(none.key, 'unavailable'); assert.equal(none.canSwitch, false); assert.match(none.detail, /no writable database/)
  const on = switchState({ available: true, state: 'on', by: 'alice', until: NOW / 1000 + 20 * 60, limits }, NOW)
  assert.equal(on.key, 'on'); assert.equal(on.tone, 'danger'); assert.match(on.detail, /by alice/); assert.match(on.detail, /20 min left/)
  assert.equal(switchState({ available: true, state: 'expired', until: NOW / 1000 - 60 }, NOW).key, 'expired')
  const off = switchState({ available: true, state: 'off', limits }, NOW)
  assert.equal(off.key, 'off'); assert.equal(off.canSwitch, true)
})

test('the on body carries the typed word and the chosen numbers; an empty field is left to the server default; off needs nothing', () => {
  assert.deepEqual(onBody({ confirm: 'DEBUG', minutes: '15', timeout: '30', onTimeout: 'release', maxPaused: '3' }),
    { enabled: true, confirm: 'DEBUG', minutes: 15, timeout_s: 30, on_timeout: 'release', max_paused: 3 })
  assert.deepEqual(onBody({ confirm: 'DEBUG', minutes: '', timeout: '', onTimeout: '', maxPaused: '' }), { enabled: true, confirm: 'DEBUG' })
  assert.deepEqual(OFF_BODY, { enabled: false })
})

test('the button only enables on the exact word from the server limits', () => {
  const sw = { limits }
  assert.equal(confirmed('DEBUG', sw), true); assert.equal(confirmed('debug', sw), false); assert.equal(confirmed(' DEBUG', sw), false); assert.equal(confirmed('', sw), false)
  assert.equal(confirmed('DEBUG', null), true)
})

test('labels and clock helpers', () => {
  assert.equal(minutesLabel(15), '15 minutes'); assert.equal(minutesLabel(60), '1 hour'); assert.equal(minutesLabel(240), '4 hours')
  assert.equal(minutesLeft(NOW / 1000 + 90, NOW), 2); assert.equal(minutesLeft(NOW / 1000 - 5, NOW), 0); assert.equal(minutesLeft(null, NOW), null)
  assert.match(clock(NOW / 1000), /^\d\d:\d\d$/); assert.equal(clock(undefined), '')
})

test('sendSwitch: PUTs JSON to the switch route; the server reason comes back as the error', async () => {
  const seen = []
  const ok = await sendSwitch(async (u, o) => { seen.push([u, o]); return { ok: true, json: async () => ({ switch: { state: 'on' } }) } }, onBody({ confirm: 'DEBUG' }))
  assert.equal(ok.error, ''); assert.equal(ok.body.switch.state, 'on')
  assert.equal(seen[0][0], SWITCH_URL); assert.equal(seen[0][1].method, 'PUT'); assert.deepEqual(JSON.parse(seen[0][1].body), { enabled: true, confirm: 'DEBUG' })
  const bad = await sendSwitch(async () => ({ ok: false, status: 422, json: async () => ({ error: 'Type DEBUG to turn debug mode on.', reason: 'confirmation_required' }) }), { enabled: true })
  assert.equal(bad.error, 'Type DEBUG to turn debug mode on.')
  const down = await sendSwitch(async () => { throw new Error('x') }, OFF_BODY)
  assert.match(down.error, /Could not reach/)
})

test('the page no longer says there is no control, and the env var is no longer required', () => {
  assert.equal(ENV_VARS[0].name, 'CC_PROXY_DEBUG'); assert.equal(ENV_VARS[0].required, false); assert.match(ENV_VARS[0].note, /locked/)
  assert.doesNotMatch(setupState({ reachable: true, debug: { enabled: false, requested: false, available: true } }).detail, /only when the proxy starts/)
})
