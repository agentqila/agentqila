import test from 'node:test'
import assert from 'node:assert/strict'
import { splitBar, splitNote, splitRows, hasSplitData, harnessLabel } from './outputSplit.js'

const split = {
  thinking_usd: 0.3, acting_usd: 0.1, answering_usd: 0.6,
  thinking_tokens: 1, acting_tokens: 1, answering_tokens: 1,
  unsplit_tokens: 0, estimated_share: 0,
}

test('bar_sums_to_100', () => {
  const bar = splitBar(split)
  assert.deepEqual(bar.map(b => b.key), ['thinking', 'acting', 'answering'])
  assert.equal(bar.reduce((s, b) => s + b.pct, 0), 100)
  const odd = splitBar({ ...split, thinking_tokens: 7, acting_tokens: 11, answering_tokens: 13 })
  assert.equal(odd.reduce((s, b) => s + b.pct, 0), 100)
  assert.equal(odd[0].tokens, 7)
  assert.equal(odd[2].usd, 0.6)
})

test('estimated_label_shown', () => {
  assert.match(splitNote({ ...split, estimated_share: 0.4 }), /estimated for Anthropic models/)
  assert.doesNotMatch(splitNote(split), /estimated/)
})

test('unsplit_note_shown', () => {
  assert.match(splitNote({ ...split, unsplit_tokens: 1234 }), /1,234 tokens not split \(recorded before this feature\)/)
  assert.equal(splitNote(split), '')
})

test('empty_split_renders_nothing', () => {
  const empty = { thinking_tokens: 0, acting_tokens: 0, answering_tokens: 0, unsplit_tokens: 500, estimated_share: 0 }
  assert.deepEqual(splitBar(empty), [])
  assert.deepEqual(splitBar(null), [])
  assert.deepEqual(splitBar(undefined), [])
  // unsplit data is never a zero-thinking claim: the note says so, the bar stays empty
  assert.match(splitNote(empty), /500 tokens not split/)
  assert.equal(splitNote(null), '')
})

test('rows_and_harness_labels', () => {
  assert.equal(harnessLabel(''), 'before split tracking')
  assert.equal(harnessLabel('claude-code'), 'claude-code')
  const rows = splitRows([{ model: 'm', ...split }, { harness: '', ...split, thinking_tokens: 0, acting_tokens: 0, answering_tokens: 0, unsplit_tokens: 9 }], 'harness')
  assert.equal(rows[1].name, 'before split tracking')
  assert.equal(rows[1].thinkingPct, null)
  assert.equal(rows[0].thinkingPct, 34)
  assert.deepEqual(splitRows(undefined, 'model'), [])
})

test('missing_key_renders_nothing', () => {
  assert.equal(hasSplitData(undefined), false)
  assert.equal(hasSplitData({}), false)
  assert.equal(hasSplitData({ output_split: null }), false)
  assert.equal(hasSplitData({ output_split: { thinking_tokens: 0 } }), true)
})
