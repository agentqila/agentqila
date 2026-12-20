'use strict'
// cc-shape conformance cases on the Node binding (raw addon, JSON text in and out): the same outcomes as the Rust
// runner (crates/cc-shape/tests/conformance.rs) and the Python one (python/tests/test_shape_conformance.py).
// Each case is {name, op, in, out}; the answer must contain every key of out. `in.raw` is sent as that exact text
// in place of the body; errors answer {error: code}.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { loadNative } = require('../rules')

const ROOT = path.join(__dirname, '..', '..', '..')
const GROUPS = [
  'crates/cc-shape/tests/conformance/slots',
  'crates/cc-shape/tests/conformance/reply',
  'crates/cc-shape/tests/conformance/moderation',
  'crates/cc-shape/tests/conformance/vault',
  'crates/cc-shape/tests/conformance/guard',
  'crates/cc-shape/tests/conformance/compress',
  'crates/cc-shape/tests/conformance/notice',
  'crates/cc-shape/tests/conformance/turn',
  'crates/cc-shape/tests/conformance/tools',
  'crates/cc-shape/tests/conformance/conv',
  'crates/cc-shape/tests/conformance/responses_route',
  'crates/cc-shape/tests/conformance/responses_slots',
  'crates/cc-shape/tests/conformance/responses_reply',
  'crates/cc-shape/tests/conformance/responses_moderation',
  'crates/cc-shape/tests/conformance/responses_vault',
  'crates/cc-shape/tests/conformance/responses_guard',
  'crates/cc-shape/tests/conformance/responses_compress',
  'crates/cc-shape/tests/conformance/responses_notice',
  'crates/cc-shape/tests/conformance/responses_turn',
  'crates/cc-shape/tests/conformance/responses_tools',
  'crates/cc-shape/tests/conformance/responses_conv',
  'crates/cc-shape/tests/conformance/responses_unknown',
  'crates/cc-shape/tests/conformance/cohere_chat',
  'crates/cc-shape/tests/conformance/gemini',
]

function contains (got, want) {
  if (want !== null && typeof want === 'object' && !Array.isArray(want)) {
    return got !== null && typeof got === 'object' && !Array.isArray(got) &&
      Object.entries(want).every(([k, v]) => k in got && contains(got[k], v))
  }
  if (Array.isArray(want)) {
    return Array.isArray(got) && got.length === want.length && want.every((w, i) => contains(got[i], w))
  }
  return got === want
}

function err (f) {
  try { return f() } catch (e) { return { error: e.message } }
}
const doc = (i, field) => ('raw' in i ? i.raw : JSON.stringify(i[field]))

function run (n, op, i) {
  const view = (f, field) => err(() => JSON.parse(f(i.family, doc(i, field))))
  switch (op) {
    case 'slots': return view(n.shapeSlots, 'body')
    case 'compress_slots': return view(n.shapeCompressSlots, 'body')
    case 'scan_only_slots': return view(n.shapeScanOnlySlots, 'body')
    case 'guard_pieces': return view(n.shapeGuardPieces, 'body')
    case 'moderation_pieces': return view(n.shapeModerationPieces, 'body')
    case 'vault_slots': return view(n.shapeVaultSlots, 'body')
    case 'reply_slots': return view(n.shapeReplySlots, 'reply')
    case 'tool_events': return view(n.shapeToolEvents, 'body')
    case 'conversation_key_input': return view(n.shapeConversationKeyInput, 'body')
    case 'starts_turn': return err(() => n.shapeStartsTurn(i.family, doc(i, 'body')))
    case 'add_moderation_notice':
      return err(() => JSON.parse(n.shapeAddModerationNotice(i.family, doc(i, 'body'), i.text)))
    case 'route': return n.shapeRoute(i.method, i.path)
    case 'try_slots': return err(() => JSON.parse(n.shapeTrySlots(i.family, doc(i, 'body'))))
    case 'set_slots': return err(() => JSON.parse(n.shapeSetSlots(doc(i, 'body'), JSON.stringify(i.edits))))
    default: throw new Error(`unknown op ${op}`)
  }
}

const n = loadNative()
const files = GROUPS.flatMap((g) =>
  fs.readdirSync(path.join(ROOT, g)).filter((f) => f.endsWith('.json')).sort().map((f) => path.join(ROOT, g, f)))

test('there are cases', () => assert.ok(files.length >= 170, `only ${files.length}`))

for (const f of files) {
  const c = JSON.parse(fs.readFileSync(f, 'utf8'))
  test(`${path.basename(path.dirname(f))}/${path.basename(f)}`, () => {
    const got = run(n, c.op, c.in)
    assert.ok(contains(got, c.out), `${c.name}: got ${JSON.stringify(got).slice(0, 2000)}`)
  })
}

test('shapeHasDuplicateKeys: repeated keys at any depth', () => {
  assert.equal(n.shapeHasDuplicateKeys(Buffer.from('{"a":1,"a":2}')), true)
  assert.equal(n.shapeHasDuplicateKeys(Buffer.from('{"x":[{"b":1,"b":2}]}')), true)
  assert.equal(n.shapeHasDuplicateKeys(Buffer.from('{"a":1,"b":{"a":2}}')), false)
})
