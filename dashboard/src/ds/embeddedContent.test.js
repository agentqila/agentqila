import test from 'node:test'
import assert from 'node:assert/strict'
import { contentView } from './embeddedContent.js'

test('a proxy request has no content block and shows nothing', () => {
  assert.equal(contentView({ request_id: 'x' }).show, false)
  assert.equal(contentView(null).show, false)
})

test('stored text is listed with plain role labels; ciphertext and withheld items carry no text', () => {
  const v = contentView({ content: { state: 'stored', why: 'w', items: [
    { seq: 1, role: 'user', text: 'hello', truncated: false }, { seq: 2, role: 'assistant', truncated: true }] } })
  assert.equal(v.show, true)
  assert.equal(v.label, 'Text stored')
  assert.deepEqual(v.items.map((i) => [i.role, i.text, i.truncated]), [['Prompt', 'hello', false], ['Reply', null, true]])
})

test('every non-stored state has its own words and keeps the server reason', () => {
  for (const s of ['encrypted', 'withheld', 'not_stored_by_policy', 'sealed', 'not_uploaded']) {
    const v = contentView({ content: { state: s, why: 'because', items: [] } })
    assert.equal(v.show, true)
    assert.notEqual(v.label, s)
    assert.equal(v.why, 'because')
  }
})
