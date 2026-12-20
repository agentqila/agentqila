import test from 'node:test'
import assert from 'node:assert/strict'
import { tabsOf, fieldsFor, bodyFrom, headerLines, errorLines, healthOf, countsLine, testLine, kindOf } from './integrations.js'

const schema = {
  families: [{ id: 'telemetry', label: 'Telemetry sinks' }, { id: 'alerts', label: 'Alerts and notifications' }, { id: 'finops', label: 'FinOps' }],
  kinds: [
    { id: 'otlp_export', family: 'telemetry', scopes: ['org'], failure_modes: ['fail_open'], default_failure_mode: 'fail_open',
      fields: [{ name: 'endpoint', label: 'Endpoint', type: 'url', required: true, help: 'h' }, { name: 'level', label: 'Level', type: 'choice', options: ['error', 'warn', 'info', 'debug'], help: 'h' }] },
    { id: 'alert_webhook', family: 'alerts', scopes: ['org', 'workspace'], failure_modes: ['fail_open'], default_failure_mode: 'fail_open',
      fields: [{ name: 'url', label: 'URL', type: 'url', required: true, help: 'h' }, { name: 'timeout', label: 'T', type: 'int', min: 1, max: 9, help: 'h' },
        { name: 'headers', label: 'Headers', type: 'header_refs', help: 'h' }, { name: 'hook', label: 'Hook', type: 'secret_ref', help: 'h' }] },
  ],
}

test('tabs follow the schema families and drop empty ones', () => {
  const t = tabsOf(schema, [{ connector_id: 'a', kind: 'alert_webhook' }, { connector_id: 'b', kind: 'otlp_export' }, { connector_id: 'c', kind: 'alert_webhook' }])
  assert.deepEqual(t.map(x => [x.id, x.rows.length, x.kinds.length]), [['telemetry', 1, 1], ['alerts', 2, 1]])
  assert.equal(tabsOf(null, null).length, 0)
})

test('a fixed set is a dropdown from the schema and a secret is a reference box', () => {
  const f = fieldsFor(kindOf(schema, 'otlp_export'), [])
  assert.equal(f.find(x => x.name === 'cfg_level').type, 'select')
  assert.deepEqual(f.find(x => x.name === 'cfg_level').options.map(o => o.value), ['error', 'warn', 'info', 'debug'])
  assert.ok(!f.some(x => x.name === 'scope'), 'a single-scope kind has no scope choice')
  const g = fieldsFor(kindOf(schema, 'alert_webhook'), [{ id: 'ws_1', name: 'One' }])
  assert.equal(g.find(x => x.name === 'scope').type, 'select')
  assert.deepEqual(g.find(x => x.name === 'workspace_id').options, [{ value: 'ws_1', label: 'One' }])
  assert.match(g.find(x => x.name === 'cfg_hook').placeholder, /env:NAME/)
  assert.equal(g.find(x => x.name === 'cfg_headers').type, 'textarea')
  assert.equal(g.find(x => x.name === 'cfg_timeout').type, 'number')
})

test('the body is built from the dialog values; blanks are left out', () => {
  const b = bodyFrom(kindOf(schema, 'alert_webhook'), { name: ' ops ', scope: 'workspace', workspace_id: 'ws_1', cfg_url: ' https://x ', cfg_timeout: '5', cfg_headers: 'X-A = env:A\n\nX-B=file:/b', cfg_hook: '' })
  assert.deepEqual(b, { kind: 'alert_webhook', name: 'ops', scope: 'workspace', config: { url: 'https://x', timeout: 5, headers: { 'X-A': 'env:A', 'X-B': 'file:/b' } }, workspace_id: 'ws_1' })
  assert.equal(bodyFrom(kindOf(schema, 'otlp_export'), { name: 'o', cfg_endpoint: 'http://c' }).scope, 'org')
  assert.deepEqual(headerLines('bad line'), { 'bad line': '' })
})

test('server errors become plain lines', () => {
  assert.deepEqual(errorLines({ errors: [{ field: 'url', message: 'no' }, { field: '', message: 'whole' }] }), ['url: no', 'whole'])
  assert.deepEqual(errorLines({ message: 'stale' }), ['stale'])
  assert.deepEqual(errorLines(null), ['The request was refused.'])
})

test('health, counters and the test verdict are worded without guessing', () => {
  assert.deepEqual(healthOf({ state: 'failing' }), { text: 'Failing', tone: 'bad' })
  assert.deepEqual(healthOf({ state: 'new_state' }), { text: 'new_state', tone: 'plain' })
  assert.equal(countsLine({ delivered: 3, queued: 0, dropped: 2, dead_lettered: 1, last_error_class: 'server_error' }), '3 sent, 0 waiting, 2 dropped, 1 gave up, last error: server error')
  assert.equal(testLine({ ok: true, latency_bucket: 'lt_100ms', error_class: '' }), 'Test passed, answered in under 100 ms.')
  assert.equal(testLine({ ok: false, latency_bucket: 'gte_2s', error_class: 'secret_unavailable' }), 'Test failed: secret unavailable (2 seconds or more).')
})

import { galleryOf, presetFields, presetBody, stripOf, stripLine, testedLine } from './integrations.js'

const gschema = { families: [{ id: 'alerts', label: 'Alerts' }, { id: 'audit_siem', label: 'Audit' }],
  presets: [{ id: 'slack', title: 'Slack', family: 'alerts', sends: 'Alert messages', tested: 'stub', asks: [{ name: 'webhook_url', label: 'W', type: 'secret_ref', required: true, help: 'h', default: '' }] },
            { id: 'splunk_hec', title: 'Splunk', family: 'audit_siem', sends: 'Audit events', tested: 'untested_live', asks: [{ name: 'region', label: 'R', type: 'choice', options: ['us', 'eu'], default: 'us', help: 'h' }] }] }

test('gallery groups by family and searches', () => {
  assert.deepEqual(galleryOf(gschema, '').map(g => [g.id, g.presets.length]), [['alerts', 1], ['audit_siem', 1]])
  assert.deepEqual(galleryOf(gschema, 'splunk').map(g => g.id), ['audit_siem'])
  assert.equal(galleryOf(gschema, 'zzz').length, 0)
})

test('preset form asks only for the missing values; a choice is a dropdown, a secret a reference box', () => {
  const f = presetFields(gschema.presets[0])
  assert.deepEqual(f.map(x => x.name), ['name', 'ask_webhook_url'])
  assert.match(f[1].placeholder, /env:NAME/)
  assert.equal(presetFields(gschema.presets[1])[1].type, 'select')
  assert.deepEqual(presetBody(gschema.presets[0], { name: ' Ops ', ask_webhook_url: ' env:X ' }), { preset: 'slack', name: 'Ops', values: { webhook_url: 'env:X' } })
  assert.match(testedLine(gschema.presets[1]), /not yet tried/)
})

test('health strip totals', () => {
  assert.equal(stripOf([]), null)
  const s = stripOf([{ enabled: true, health: { state: 'healthy', delivered: 5 } }, { enabled: true, health: { state: 'failing', dropped: 2, dead_lettered: 1 } }, { enabled: false, health: { state: 'disabled' } }])
  assert.equal(stripLine(s), '2 of 3 on, 5 delivered, 1 failing, 2 dropped, 1 gave up')
})
