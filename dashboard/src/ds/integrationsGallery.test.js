import test from 'node:test'
import assert from 'node:assert/strict'
import { purposeGroups, cardFacts, draftBody, canSave, draftLines, draftPassed, offBanner, deadLine, runLine, testHint } from './integrationsGallery.js'

const g = {
  purposes: [{ id: 'telemetry', label: 'Send telemetry' }, { id: 'pull', label: 'Pull', empty: 'none yet' }],
  presets: [{ id: 'a', title: 'Alpha', sends: 'x', purpose: 'telemetry', leaves: 'metadata', fail_note: 'open', egress: 'checked', secret_refs: ['k'], asks: [{ name: 'k', label: 'Key' }] },
    { id: 'f', title: 'File', sends: 'y', purpose: 'telemetry', leaves: 'metadata', egress: 'local_file' }],
}

test('groups follow the purposes; an empty one stays unless searching', () => {
  assert.deepEqual(purposeGroups(g, '').map(x => [x.id, x.presets.length]), [['telemetry', 2], ['pull', 0]])
  assert.deepEqual(purposeGroups(g, 'alp').map(x => x.id), ['telemetry'])
})

test('card facts: leaves, fail note, secret labels and the egress wording', () => {
  const f = cardFacts(g.presets[0], true)
  assert.match(f.leaves, /Metadata only/)
  assert.deepEqual(f.secrets, ['Key'])
  assert.match(f.egress, /refused/)
  assert.match(cardFacts(g.presets[1], false).egress, /local file/)
})

test('save waits for a passing test unless overridden', () => {
  assert.equal(canSave({ passed: false, override: false }), false)
  assert.equal(canSave({ passed: true }), true)
  assert.equal(canSave({ override: true }), true)
  assert.equal(canSave({ passed: true, busy: true }), false)
})

test('draft verdict lines report references as set or not set, never a value', () => {
  const ok = { ok: true, secrets: [{ label: 'Token', reference: 'env:T', set: false }], egress: { ok: true, checked: true }, result: { ok: true, latency_bucket: 'lt_100ms' } }
  const lines = draftLines(ok)
  assert.equal(lines[0].tone, 'warn')
  assert.match(lines[0].text, /env:T is not set/)
  assert.equal(draftPassed(ok), true)
  assert.equal(draftPassed({ ok: true, result: { ok: false } }), false)
  assert.deepEqual(draftLines({ ok: false, errors: [{ field: 'url', message: 'bad' }] }), [{ tone: 'bad', text: 'url: bad' }])
  assert.deepEqual(draftBody({ id: 'a', title: 'A', asks: [{ name: 'k' }] }, { name: 'n', ask_k: ' env:X ' }), { preset: 'a', values: { k: 'env:X' } })
})

test('the off banner says why and where to switch it on', () => {
  assert.equal(offBanner({ enabled: true }), null)
  assert.match(offBanner({ enabled: false, reason: 'auto_shared' }).body, /shared install/)
  assert.match(offBanner({ enabled: false, reason: 'off_setting' }).body, /CC_CONNECTORS=on/)
  assert.match(deadLine({ event_class: 'audit', event_id: 'e1', error_class: 'http_5xx', attempts: 3 }), /3 tries/)
})

test('the pull group lists its presets and the connectors that are coming, with the reason', () => {
  const schema = {
    purposes: [{ id: 'pull', label: 'Pull usage and billing', empty: 'none yet' }],
    presets: [{ id: 'anthropic_usage_pull', title: 'Anthropic usage and cost (pull)', sends: 'x', purpose: 'pull', leaves: 'usage_read', egress: 'provider_host', secret_refs: ['admin_key'], asks: [{ name: 'admin_key', label: 'Admin API key' }],
      pull: { reads: 'Daily tokens', permission: 'An Admin API key', key_advice: 'Use a read-only key.', hosts: ['api.anthropic.com'] } }],
    coming: [{ id: 'aws_cost_explorer', title: 'AWS Bedrock (Cost Explorer)', purpose: 'pull', reason: 'signing is not built yet' }],
  }
  const [grp] = purposeGroups(schema, '')
  assert.deepEqual([grp.presets.length, grp.coming.length], [1, 1])
  assert.deepEqual(purposeGroups(schema, 'aws').map(x => [x.presets.length, x.coming.length]), [[0, 1]])
  const f = cardFacts(schema.presets[0], true)
  assert.match(f.egress, /only api\.anthropic\.com/)
  assert.match(f.leaves, /Read only/)
  assert.equal(f.permission, 'An Admin API key')
  assert.match(f.keyAdvice, /read-only/)
  assert.match(testHint(schema.presets[0]), /read request for one day/)
  assert.match(testHint({ purpose: 'alerts' }), /marker event/)
})

test('a run line is metadata only', () => {
  assert.equal(runLine({ started_at: '2026-11-23T04:00:00+00:00', trigger_kind: 'schedule', window_start: '2026-11-20', window_end: '2026-11-23', outcome: 'ok', day_rows: 6, requests: 3 }),
    '2026-11-23 04:00 (scheduled) 2026-11-20 to 2026-11-23: 6 day and model rows, 3 requests')
  assert.match(runLine({ started_at: '2026-11-23T04:00:00', trigger_kind: 'manual', outcome: 'failed', error_class: 'rate_limited', requests: 1 }), /Pull now.*failed: rate limited, 1 request$/)
})
