import test from 'node:test'
import assert from 'node:assert/strict'
import { platformStrip } from './platformStrip.js'

const good = { proxy: { state: 'measured', reachable: true, core_build_match: true, version_match: true },
  policy: { state: 'measured', loaded_age_s: 30, rules_loaded: true, rules_error: false, load_failures: 0 },
  recording: { state: 'measured', outbox: true, backlog: 0, backlog_age_s: 0, quarantined: 0, idem_index: 'valid', errors: false } }
const by = (parts) => Object.fromEntries(parts.map(p => [p.id, p]))
const NOW = 1_800_000_000

test('embedded deployment needs no proxy and does not invent runtime health', () => {
  const p = by(platformStrip({ connected: true, platform: { execution_mode: 'embedded' } }))
  assert.equal(p.proxy.state, 'Not applicable')
  assert.match(p.proxy.text, /not used in embedded mode/)
  assert.equal(p.policy.state, 'Unavailable')
  assert.equal(p.recording.state, 'Unavailable')
  assert.equal(p.live.state, 'Measured')
})

test('four separate answers, each its own state; the stream is not the platform', () => {
  const p = by(platformStrip({ connected: true, everConnected: true, platform: good, sources: { sources: [{ id: 'proxy', detail: { last_request_at: NOW - 120 } }] }, now: NOW }))
  assert.deepEqual(Object.keys(p), ['live', 'proxy', 'policy', 'recording'])
  assert.deepEqual(Object.values(p).map(x => x.state), ['Measured', 'Measured', 'Measured', 'Measured'])
  assert.match(p.proxy.text, /reachable.*up to date.*last request 2 min ago/)
  assert.match(p.live.tip, /proxy, enforcement and recording health are separate/)
})

test('a dropped stream does not touch the proxy state, and an unreachable proxy does not touch the stream', () => {
  const a = by(platformStrip({ connected: false, everConnected: true, platform: good }))
  assert.equal(a.live.state, 'Stale'); assert.equal(a.live.text, 'reconnecting'); assert.equal(a.proxy.state, 'Measured')
  const down = { ...good, proxy: { state: 'unavailable', reachable: false } }
  const b = by(platformStrip({ connected: true, everConnected: true, platform: down }))
  assert.equal(b.live.state, 'Measured'); assert.equal(b.proxy.state, 'Unavailable'); assert.match(b.proxy.text, /did not answer/)
  assert.equal(by(platformStrip({ connected: false, everConnected: false, platform: good })).live.state, 'Unavailable')
})

test('policy and recording wording: stale, partial, unavailable', () => {
  const stale = by(platformStrip({ connected: true, platform: { ...good, policy: { state: 'stale', loaded_age_s: 4000, rules_loaded: true } } }))
  assert.equal(stale.policy.state, 'Stale'); assert.match(stale.policy.text, /loaded 67 min ago/)
  const part = by(platformStrip({ connected: true, platform: { ...good, policy: { ...good.policy, rules_error: true } } }))
  assert.equal(part.policy.state, 'Partial')
  const rec = by(platformStrip({ connected: true, platform: { ...good, recording: { state: 'stale', backlog: 9, backlog_age_s: 900, quarantined: 1, idem_index: 'invalid', errors: true } } }))
  assert.equal(rec.recording.state, 'Stale'); assert.match(rec.recording.text, /backlog 9.*oldest 15 min.*1 quarantined.*index invalid/)
  const off = by(platformStrip({ connected: true, platform: { ...good, recording: { state: 'unavailable' }, policy: { state: 'unavailable' } } }))
  assert.equal(off.recording.state, 'Unavailable'); assert.equal(off.policy.state, 'Unavailable')
  const core = by(platformStrip({ connected: true, platform: { ...good, proxy: { ...good.proxy, core_build_match: false } } }))
  assert.equal(core.proxy.state, 'Stale')
})

test('before the first answer: checking; a failed read with no answer: Unavailable; a failed refresh: Stale, not healthy', () => {
  const first = by(platformStrip({ connected: true, platform: null, platformError: '' }))
  assert.equal(first.proxy.state, 'loading'); assert.equal(first.live.state, 'Measured')
  assert.equal(by(platformStrip({ connected: true, platform: null, platformError: 'HTTP 500' })).policy.state, 'Unavailable')
  const kept = by(platformStrip({ connected: true, platform: good, platformError: 'timeout', hadPlatform: true }))
  assert.deepEqual(['proxy', 'policy', 'recording'].map(k => kept[k].state), ['Stale', 'Stale', 'Stale'])
})
