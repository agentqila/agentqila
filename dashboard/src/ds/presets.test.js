import test from 'node:test'
import assert from 'node:assert/strict'
import { applyPreset, changeLine, lockedChanges, savableChanges, startupChanges } from './presets.js'

const preset = { id: 'team', changes: [
  { name: 'CC_DEPLOYMENT_MODE', from: 'proxy', to: 'hybrid' },
  { name: 'CC_COMPLIANCE_FRAMEWORKS', from: 'on', to: 'off' },
  { name: 'CC_GOVERNANCE_MODE', from: '', to: 'observe' },
] }
const inst = { CC_DEPLOYMENT_MODE: { editable: true, locked: false }, CC_COMPLIANCE_FRAMEWORKS: { editable: true, locked: true } }

test('the diff splits into saveable, locked and startup-only changes', () => {
  assert.deepEqual(savableChanges(preset, inst).map(c => c.name), ['CC_DEPLOYMENT_MODE'])
  assert.deepEqual(lockedChanges(preset, inst).map(c => c.name), ['CC_COMPLIANCE_FRAMEWORKS'])
  assert.deepEqual(startupChanges(preset, inst).map(c => c.name), ['CC_GOVERNANCE_MODE'])
  assert.equal(changeLine(preset.changes[2]), 'CC_GOVERNANCE_MODE: (unset) -> observe')
  assert.deepEqual(savableChanges(null, inst), [])
})

test('apply saves each savable change with its value and stops at the first refusal', async () => {
  const calls = []
  const ok = async (path, opts) => { calls.push([path, JSON.parse(opts.body).value]); return { ok: true, json: async () => ({ items: [] }) } }
  const r = await applyPreset(ok, preset, inst)
  assert.deepEqual(r, { error: '', saved: ['CC_DEPLOYMENT_MODE'] })
  assert.deepEqual(calls, [['/api/settings/instance/CC_DEPLOYMENT_MODE', 'hybrid']])
  const bad = async () => ({ ok: false, status: 422, json: async () => ({ reason: 'must be one of: proxy' }) })
  const r2 = await applyPreset(bad, preset, inst)
  assert.ok(r2.error.startsWith('CC_DEPLOYMENT_MODE:') && r2.saved.length === 0)
})
