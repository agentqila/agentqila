'use strict'
// cc-handoff-gov conformance on the Node binding: every case (crates/cc-handoff-gov/tests/conformance/*.json) through
// the raw addon (HandoffGovernor, JSON text in and out), with the same outcomes as the Rust runner
// (crates/cc-handoff-gov/tests/conformance.rs, whose header documents the step language) and the Python runner
// (python/tests/test_handoff_gov_conformance.py).
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { loadNative } = require('../handoff')

const DIR = path.join(__dirname, '..', '..', '..', 'crates', 'cc-handoff-gov', 'tests', 'conformance')
const CASES = fs.readdirSync(DIR).filter((f) => f.endsWith('.json')).sort()
const clone = (v) => JSON.parse(JSON.stringify(v))

function pointer(value, ptr) {
  for (const part of ptr.split('/').filter((p) => p !== '')) value = Array.isArray(value) ? value[Number(part)] : value[part]
  return value
}

function setPointer(value, ptr, next) {
  const parts = ptr.split('/').filter((p) => p !== '')
  const parent = parts.length > 1 ? pointer(value, '/' + parts.slice(0, -1).join('/')) : value
  const last = parts[parts.length - 1]
  if (Array.isArray(parent)) parent[Number(last)] = next
  else parent[last] = next
}

function deref(vars, ref) {
  const base = vars[ref.$item]
  return clone('pointer' in ref ? pointer(base, ref.pointer) : base)
}

function run(n, kase, name) {
  const policy = kase.policy === null ? null : JSON.stringify(kase.policy)
  const g = new n.HandoffGovernor(JSON.stringify(kase.config), Buffer.from(kase.key_hex, 'hex'), policy, undefined, Buffer.alloc(16, 7))
  const vars = {}
  const sealed = [] // every content string the case seals: no decision record may hold one
  kase.steps.forEach((step, i) => {
    const at = `${name} step ${i}`
    const now = step.now ?? 0
    if ('seal' in step) {
      const draft = { ...step.seal }
      draft.items = draft.items.map((it) => ('$item' in it ? deref(vars, it) : it))
      for (const it of draft.items) if (typeof it.content === 'string') sealed.push(it.content)
      if ('error' in step) {
        assert.throws(() => g.seal(JSON.stringify(draft), now), (e) => e.message.split(':')[0] === step.error, at)
      } else {
        vars[step.as] = JSON.parse(g.seal(JSON.stringify(draft), now))
      }
    } else if ('modify' in step) {
      const value = clone(vars[step.modify])
      for (const [ptr, next] of Object.entries(step.set)) setPointer(value, ptr, next)
      vars[step.as] = value
    } else if ('import' in step) {
      const src = step.import
      const pkg = JSON.stringify(typeof src === 'string' ? vars[src] : src.raw)
      const d = JSON.parse(g.importPackage(pkg, step.recipient, now))
      const e = step.expect
      assert.equal(d.verdict, e.verdict, at)
      assert.equal(d.record.verdict, e.verdict, at)
      if ('verified' in e) assert.equal(d.record.verified, e.verified, at)
      assert.deepEqual(d.record.reasons.map((r) => r.code), e.reasons, at)
      if ('rules' in e) assert.deepEqual(d.record.reasons.map((r) => `${r.rule_id}@${r.rule_version}`), e.rules, at)
      const released = d.items.map((it) => it.content).join('\n')
      for (const s of e.released_contains ?? []) assert.ok(released.includes(s), `${at}: released lacks ${s}`)
      for (const s of e.released_excludes ?? []) assert.ok(!released.includes(s), `${at}: released holds ${s}`)
      const record = JSON.stringify(d.record)
      for (const s of e.record_excludes ?? []) assert.ok(!record.includes(s), `${at}: record holds ${s}`)
      for (const c of sealed) assert.ok(!record.includes(c), `${at}: record holds sealed content ${c}`)
      if ('label_present' in e) assert.ok(d.record.items.some((o) => o.labels.includes(e.label_present)), at)
      if (d.verdict === 'block') assert.ok(d.items.length === 0 && d.vault_entries.length === 0, `${at}: a block releases nothing`)
      if ('as' in step) vars[step.as] = d.items
    } else if ('compress' in step) {
      vars[step.as] = JSON.parse(g.compressItem(JSON.stringify(deref(vars, step.compress)), step.level))
    } else {
      assert.fail(`${at}: unknown step`)
    }
  })
}

test('every handoff conformance case on the Node binding', async (t) => {
  const n = loadNative()
  assert.ok(CASES.length >= 9, `${CASES.length} cases`)
  let ran = 0
  for (const file of CASES) {
    await t.test(file, () => { run(n, JSON.parse(fs.readFileSync(path.join(DIR, file), 'utf8')), file); ran += 1 })
  }
  assert.equal(ran, CASES.length)
})

test('every Rust case is replayed', () => {
  for (const f of ['01_allowed.json', '02_redacted.json', '03_blocked.json', '04_i7_inheritance.json', '05_i8_no_release_after_block.json',
    '06_legacy_local.json', '07_legacy_shared.json', '08_precedence.json', '09_legacy_does_not_burn_replay.json']) assert.ok(CASES.includes(f), f)
})
