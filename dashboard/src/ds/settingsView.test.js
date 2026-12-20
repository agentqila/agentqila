import test from 'node:test'
import assert from 'node:assert/strict'
import { groupByLevel, setCount, otelModel, catalogueGroups, privacyModel } from './settingsView.js'

test('groupByLevel keeps level order and drops empty levels; setCount ignores defaults', () => {
  const items = [{ level: 'Namespace', source: 'UI' }, { level: 'Instance', source: 'default' }, { level: 'Instance', source: 'env var' }]
  assert.deepEqual(groupByLevel(items).map(g => g.level), ['Instance', 'Namespace'])
  assert.equal(setCount(items), 2)
  assert.deepEqual(groupByLevel(null), [])
})

test('otel: off by default says nothing leaves; counts null without a proxy report', () => {
  const off = otelModel({ enabled: false, available: true, proxy: { reachable: false } })
  assert.equal(off.state, 'off'); assert.equal(off.exportOff, true); assert.match(off.status, /nothing leaves/)
  assert.equal(off.droppedFields, null); assert.equal(off.signals[0].exported, null)
  assert.equal(otelModel(null).state, 'unknown')
  const on = otelModel({ enabled: true, available: true, level: 'warn', endpoint: 'https://c:4318', headers_set: true,
    proxy: { reachable: true, otel: { traces: { exported: 3, failed: 1, dropped: 4 }, dropped_fields: 2 } } })
  assert.equal(on.signals[0].dropped, 4)
  assert.equal(off.signals[0].dropped, null)
  assert.equal(on.state, 'on'); assert.equal(on.signals[0].exported, 3); assert.equal(on.droppedFields, 2); assert.equal(on.headersSet, true)
  assert.equal(otelModel({ enabled: true, available: false, reason: 'no sdk', proxy: {} }).state, 'degraded')
})

test('catalogue groups come out in a fixed order', () => {
  const g = catalogueGroups({ groups: { local_only: [{ name: 'a' }], public: [{ name: 'b' }], odd: [{ name: 'c' }], pseudonymized: [] } })
  assert.deepEqual(g.map(x => x.key), ['public', 'local_only', 'odd'])
})

test('privacy: only Standard is active; unknown when the proxy does not report', () => {
  const p = privacyModel({ recording: { store_content: false }, vault_key: false, rows: 0, by_protection: {} }, null)
  assert.equal(p.storage, 'off'); assert.equal(p.keySet, false); assert.equal(p.vault, 'nothing stored')
  assert.deepEqual(p.modes.map(m => m.note), ['Current', 'Available', 'Available'])
  const q = privacyModel({ recording: null }, null, { floor: 'encrypted', key_set: true, workspaces: { ws_default: { mode: 'sealed', effective: 'sealed' } } })
  assert.equal(q.mode, 'sealed'); assert.equal(q.floor, 'encrypted'); assert.equal(q.wsOverride, 'sealed'); assert.equal(q.keySet, true)
  assert.deepEqual(q.modes.map(m => m.note), ['Available', 'Available', 'Current'])
  const u = privacyModel({ recording: null }, { vault_key: true })
  assert.equal(u.storage, 'unknown'); assert.equal(u.keySet, true)
  assert.equal(privacyModel({ recording: { store_content: true, content_protection: 'tokenized' }, by_protection: { tokenized: 4 } }, null).vault, 'in use')
})

import { MODE_DETAILS, MODE_METADATA, keyStatus, allowedModes, changeKind, keyMgmtModel, keyConfirmName, KEY_PROVIDERS } from './settingsView.js'

test('privacy modes: a workspace may only be as strict as the floor; weakening is detected', () => {
  assert.deepEqual(allowedModes('ws_default', 'encrypted'), ['encrypted', 'sealed'])
  assert.deepEqual(allowedModes('org', 'sealed'), ['standard', 'encrypted', 'sealed'])
  assert.deepEqual(allowedModes('ws_default', 'standard'), ['standard', 'encrypted', 'sealed'])
  assert.equal(changeKind('sealed', 'encrypted'), 'weaken')
  assert.equal(changeKind('standard', 'sealed'), 'tighten')
  assert.equal(changeKind('encrypted', 'encrypted'), 'same')
})

test('privacy modes: three modes, sealed ones show metadata only, key status follows the vault key', () => {
  assert.deepEqual(Object.keys(MODE_DETAILS), ['standard', 'encrypted', 'sealed'])
  assert.equal(MODE_DETAILS.standard.sealed, false)
  assert.ok(MODE_DETAILS.encrypted.sealedWhy && MODE_DETAILS.sealed.sealedWhy)
  assert.equal(MODE_METADATA.length, 6)
  assert.equal(keyStatus('encrypted', true).label, 'Key present')
  assert.equal(keyStatus('encrypted', false).act, 'Set the key')
  assert.equal(keyStatus('encrypted', null).restore, 'unknown')
  assert.match(keyStatus('sealed', true).restore, /refused/)
  assert.equal(keyStatus('standard', false).restore, 'not applicable')
})

test('key management model: each health has a label, a tone and the actions it allows', () => {
  const base = { provider: 'aws', key_ref: 'arn:aws:kms:eu-west-1:1:key/a', key_version: 3, status: 'active', envelope_rows: 4, legacy_rows: 1 }
  const ok = keyMgmtModel({ ...base, health: 'ok' })
  assert.equal(ok.label, 'Key service key active'); assert.equal(ok.tone, 'ok')
  assert.deepEqual([ok.canRotate, ok.canDisable, ok.canEnable], [true, true, false])
  assert.equal(ok.keyId, base.key_ref); assert.deepEqual(ok.rows, { envelope: 4, legacy: 1 })
  const off = keyMgmtModel({ ...base, status: 'disabled', health: 'disabled' })
  assert.deepEqual([off.canRotate, off.canDisable, off.canEnable], [false, false, true]); assert.equal(off.tone, 'bad')
  assert.equal(keyMgmtModel({ ...base, health: 'revoked' }).label, 'Revoked in the key service')
  assert.equal(keyMgmtModel({ ...base, health: 'unreachable' }).tone, 'warn')
  const local = keyMgmtModel({ provider: 'local', health: 'local', status: 'active' })
  assert.equal(local.envelope, false); assert.deepEqual([local.canRotate, local.canDisable], [false, false])
  assert.equal(keyMgmtModel(null).label, 'Not reported'); assert.equal(keyMgmtModel({ provider: 'weird' }).provider, 'local')
  assert.deepEqual(KEY_PROVIDERS.map(p => p[0]), ['local', 'aws', 'azure', 'gcp'])
})


test('counts counted in the background: counting… / as of <time>, never a fake zero', async () => {
  const { countsMarker, keyMgmtModel } = await import('./settingsView.js')
  assert.deepEqual(countsMarker({ counts_state: 'computing', counts_at: null }), { state: 'computing', ready: false, note: 'counting…' })
  assert.equal(countsMarker({ counts_state: 'unavailable' }).ready, false)
  const fresh = countsMarker({ counts_state: 'fresh', counts_at: '2026-11-15T10:00:00+00:00' })
  assert.equal(fresh.ready, true)
  assert.match(fresh.note, /^as of /)
  assert.deepEqual(countsMarker({ rows: 3 }), { state: '', ready: true, note: '' }) // an older server without the marker
  const computing = { recording: { store_content: true }, rows: 0, by_protection: {}, counts_state: 'computing', counts_at: null }
  const p = privacyModel(computing, null)
  assert.equal(p.rows, null)
  assert.equal(p.rowsNote, 'counting…')
  const est = privacyModel({ ...computing, rows: 1290000, approximate: true }, null)
  assert.equal(est.rows, 1290000)
  assert.equal(est.rowsApprox, true)
  const k = keyMgmtModel({ provider: 'aws', health: 'ok', status: 'active', envelope_rows: 0, legacy_rows: 0, counts_state: 'computing' })
  assert.equal(k.rows, null)
  assert.equal(k.rowsNote, 'counting…')
  const k2 = keyMgmtModel({ provider: 'aws', health: 'ok', status: 'active', envelope_rows: 3, legacy_rows: 1, counts_state: 'stale', counts_at: '2026-11-15T10:00:00Z' })
  assert.deepEqual(k2.rows, { envelope: 3, legacy: 1 })
})

test('the name typed to disable the key is the last part of its reference', () => {
  assert.equal(keyConfirmName('arn:aws:kms:eu-west-1:111122223333:key/1234abcd-12ab-34cd-56ef-1234567890ab'), '1234abcd-12ab-34cd-56ef-1234567890ab')
  assert.equal(keyConfirmName('https://vault.example.net/keys/payroll-master'), 'payroll-master')
  assert.equal(keyConfirmName(''), 'installation key')
  assert.equal(keyConfirmName(null), 'installation key')
})
