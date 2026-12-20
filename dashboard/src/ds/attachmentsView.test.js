import test from 'node:test'
import assert from 'node:assert/strict'
import { attachmentsModel } from './attachmentsView.js'

test('tiles, blocks and the repeat share', () => {
  const m = attachmentsModel({ uploads: 12, repeat_uploads: 2, inclusions: 40, repeat_inclusions: 10, unique_attachments: 9, reference_only: 1,
    mapped: 8, estimated: 6, unavailable: 2, est_tokens: 5400, by_block: [{ block: 'user', n: 30 }], note: 'estimates' })
  assert.equal(m.tiles[0].value, '12')
  assert.equal(m.repeatShare, '25%')
  assert.equal(m.estimate.tokens, '5,400')
  assert.equal(m.estimate.unavailable, 2)
  assert.deepEqual(m.blocks, [{ block: 'user', n: 30 }])
  assert.equal(m.empty, false)
})

test('nothing recorded is empty, tokens are not shown as zero, and a bad answer is null', () => {
  const m = attachmentsModel({ uploads: 0, repeat_uploads: 0, inclusions: 0, repeat_inclusions: 0, unique_attachments: 0, reference_only: 0, mapped: 0, estimated: 0, unavailable: 3, est_tokens: 0, by_block: [] })
  assert.equal(m.empty, true); assert.equal(m.estimate.tokens, null); assert.equal(m.repeatShare, null)
  assert.equal(attachmentsModel({ error: 'x' }), null)
})
