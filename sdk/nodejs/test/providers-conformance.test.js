'use strict'
// Provider profile registry through the Node addon: the shared conformance fixture (also run by Rust and Python), the
// previous-good-set rule, the control guard and the content-free audit. The decisions are Rust's; this checks the
// binding carries them.
const { test, beforeEach } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { loadNative } = require('../rules')

const FIXTURE = JSON.parse(fs.readFileSync(path.join(__dirname, '..', '..', '..', 'python', 'tests', 'fixtures', 'provider_profiles.json'), 'utf8'))
const ROW_KEYS = ['input_tokens', 'cache_read_tokens', 'cache_write_tokens', 'cache_write_1h_tokens', 'output_tokens']
const n = loadNative()
beforeEach(() => n.providersReset())

test('host detection matches the fixture', () => {
  for (const c of FIXTURE.detect) {
    const got = JSON.parse(n.providersDetect(c.target))
    assert.equal(got.status, c.status, c.target)
    for (const k of ['profile', 'family', 'wire_api']) if (k in c) assert.equal(got[k], c[k], `${c.target} ${k}`)
    const want = ['profile', 'local'].includes(c.status) ? null : c.status === 'disabled' ? 'provider_disabled' : 'unsupported_provider'
    assert.equal(n.providersCheck(c.target), want, c.target)
  }
})

test('operator tables match the fixture', () => {
  for (const c of FIXTURE.load) {
    n.providersReset()
    const audit = JSON.parse(n.providersLoad(JSON.stringify(c.text)))
    assert.equal(audit.ok, c.ok, c.name)
    if (c.ok) {
      assert.deepEqual([audit.added, audit.overridden], [c.added, c.overridden], c.name)
      const got = JSON.parse(n.providersDetect(c.then_detect.target))
      assert.equal(got.status, c.then_detect.status, c.name)
      assert.equal(got.profile, c.then_detect.profile, c.name)
    } else {
      const codes = new Set(audit.issues.map((i) => i.code))
      for (const w of c.codes) assert.ok(codes.has(w), `${c.name}: ${[...codes]}`)
      assert.equal(JSON.parse(n.providersDetect('https://llm.acme.corp')).status, 'unknown', c.name)
    }
  }
})

test('usage rows match the fixture', () => {
  for (const c of FIXTURE.usage) {
    const row = JSON.parse(n.usageRowProfile(c.profile, 'm', JSON.stringify(c.usage)))
    assert.deepEqual(Object.fromEntries(ROW_KEYS.map((k) => [k, row[k]])), c.row, c.name)
  }
  assert.throws(() => n.usageRowProfile('sk-secret', 'm', '{}'), (e) => e.message === 'bad_profile')
  assert.throws(() => n.usageRowProfile('openai', 'm', 'sk-secret'), (e) => e.message === 'bad_usage')
})

test('a refused load keeps the previous good table and the audit carries no content', () => {
  assert.equal(JSON.parse(n.providersLoad(JSON.stringify(FIXTURE.load[0].text))).ok, true)
  const audit = n.providersLoad(JSON.stringify({ profiles: [{ id: 'x', family: 'sk-ant-api03-LEAK', hosts: ['x.corp'] }] }))
  assert.equal(JSON.parse(audit).ok, false)
  assert.ok(!audit.includes('LEAK'))
  assert.equal(JSON.parse(n.providersDetect('https://llm.acme.corp')).profile, 'acme')
  assert.equal(n.providersAudit(), audit)
  const eff = JSON.parse(n.providersEffective())
  assert.equal(eff.profiles.find((p) => p.id === 'acme').source, 'operator')
})

test('the operator file loads from a path (JSON and YAML)', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'ccprov-'))
  const j = path.join(dir, 'p.json')
  fs.writeFileSync(j, JSON.stringify({ schema: 'cc.providers/1', profiles: FIXTURE.load[0].text.profiles }))
  assert.deepEqual(JSON.parse(n.providersLoadFile(j)).added, ['acme'])
  n.providersReset()
  const y = path.join(dir, 'p.yaml')
  fs.writeFileSync(y, 'profiles:\n  - id: acme\n    family: openai_chat\n    hosts: [llm.acme.corp]\n    auth: {kind: bearer}\n    usage: {input: [prompt_tokens], output: [completion_tokens]}\n')
  assert.deepEqual(JSON.parse(n.providersLoadFile(y)).added, ['acme'])
  assert.equal(JSON.parse(n.providersLoadFile(path.join(dir, 'missing.json'))).issues[0].code, 'file_unreadable')
})

test('a profile cannot disable a control', () => {
  for (const control of ['scan', 'redact', 'pii', 'moderation', 'guard', 'tool_gate', 'budget', 'secrets', 'compression']) {
    const row = { ...FIXTURE.load[0].text.profiles[0], [control]: false }
    const audit = JSON.parse(n.providersLoad(JSON.stringify({ profiles: [row] })))
    assert.equal(audit.ok, false, control)
    assert.equal(audit.issues[0].code, 'control_disable_attempt', control)
  }
})

test('adding a compatible provider needs no code change', () => {
  assert.equal(n.providersCheck('https://llm.acme.corp/v1'), 'unsupported_provider')
  n.providersLoad(JSON.stringify(FIXTURE.load[0].text))
  assert.equal(n.providersCheck('https://llm.acme.corp/v1'), null)
})
