// Workspace Protection settings (GET/PUT /api/settings/protection): the panel model, the PUT body, placement on the
// workspace Settings page only. Pure + source-level checks (no DOM in the node runner).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { PROTECTION_URL, protectionModel, protectionBody, sourceText } from './protectionSettings.js'

const src = p => readFileSync(new URL(p, import.meta.url), 'utf8')
const field = (o) => ({ effective: 'standard', source: 'install_floor', minimum: 'standard', raised: false,
  allowed: ['standard', 'encrypted', 'sealed'], install_floor: 'standard', organization: null, workspace: null, ...o })
const view = (o = {}) => ({
  workspace_id: 'w1', modes: ['standard', 'encrypted', 'sealed'], flag_values: ['on', 'off'],
  encryption_key_present: false, install_known: true, can_edit: true, edit_privilege: 'config',
  fields: {
    privacy_mode: field({}),
    content_storage: field({ effective: 'on', minimum: 'on', allowed: ['on', 'off'], install_floor: 'on' }),
    debug_logs: field({ effective: 'off', minimum: 'off', allowed: ['off'], install_floor: 'off', workspace: 'on', raised: true }),
  }, ...o })

test('the url is the workspace-scoped route', () => {
  assert.equal(PROTECTION_URL, '/api/settings/protection')
})

test('source names the level, and a raised value says by what', () => {
  assert.equal(sourceText(field({})), 'install floor')
  assert.equal(sourceText(field({ source: 'this_workspace' })), 'this workspace')
  assert.equal(sourceText(field({ source: 'organization' })), 'organization')
  assert.equal(sourceText(field({ effective: 'off', raised: true, source: 'install_floor' }), 'debug_logs'), 'raised to Off by the install floor')
})

test('options below the floor are disabled with the reason, Encrypted without a key too', () => {
  const m = protectionModel(view({ fields: { ...view().fields, privacy_mode: field({ minimum: 'encrypted', allowed: ['encrypted', 'sealed'] }) } }))
  const pm = m.rows.find(r => r.field === 'privacy_mode')
  assert.deepEqual(pm.choices.map(c => [c.value, c.disabled]), [['standard', true], ['encrypted', true], ['sealed', false]])
  assert.match(pm.choices[0].reason, /below the floor/)
  assert.match(pm.choices[1].reason, /no encryption key/i)
  assert.equal(m.keyPresent, false)
  const dl = m.rows.find(r => r.field === 'debug_logs')
  assert.equal(dl.minimumLabel, 'Off')
  assert.equal(dl.choices.find(c => c.value === 'on').disabled, true)
})

test('Standard is labelled with what it does (redacted) and there is no fourth mode', () => {
  const pm = protectionModel(view()).rows[0]
  assert.equal(pm.choices.length, 3)
  assert.match(pm.choices[0].label, /Standard \(redacted\)/)
})

test('without the privilege save is disabled and names the privilege', () => {
  const m = protectionModel(view({ can_edit: false }))
  assert.equal(m.canEdit, false)
  assert.match(m.denyReason, /config/)
  assert.match(m.denyReason, /this workspace/)
})

test('the body always carries all three fields; inherit is null; revert sends three nulls', () => {
  assert.deepEqual(protectionBody({ privacy_mode: 'sealed', content_storage: '', debug_logs: 'off' }),
    { body: { privacy_mode: 'sealed', content_storage: null, debug_logs: 'off' } })
  assert.ok(protectionBody({ privacy_mode: 'redacted' }).error)
  assert.deepEqual(protectionBody(null), { body: { privacy_mode: null, content_storage: null, debug_logs: null } })
  assert.deepEqual(protectionBody({ privacy_mode: 'sealed' }).body, { privacy_mode: 'sealed', content_storage: null, debug_logs: null })
})

test('placement: the workspace Settings General tab renders it; the account Settings page does not', () => {
  const ws = src('../pages/workspace/WorkspaceSettings.jsx')
  assert.match(ws, /import \{ ProtectionSettings \} from '\.\.\/\.\.\/components\/ds\/ProtectionSettings'/)
  assert.match(ws, /<ProtectionSettings \/>/)
  assert.doesNotMatch(src('../pages/Settings.jsx'), /ProtectionSettings/)
  assert.doesNotMatch(src('../pages/account/AccountSettings.jsx'), /ProtectionSettings/)
})

test('the panel has a WhyDo and no secret input', () => {
  const c = src('../components/ds/ProtectionSettings.jsx')
  assert.match(c, /<WhyDo /)
  assert.doesNotMatch(c, /type="password"|encryption_key"/)
})
