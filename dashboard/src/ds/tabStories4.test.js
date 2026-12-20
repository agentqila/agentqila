import test from 'node:test'
import assert from 'node:assert/strict'
import { abCompareStory } from './tabStories.js'

test('compare runs: no passthrough runs says there is nothing to compare, never a percentage', () => {
  const s = abCompareStory({ tests: 0, a_total_tokens: 12415700, b_total_tokens: 0, savings_pct: null, per_source: [] })
  assert.match(s.text, /No run used the passthrough \(B\) variant in the last 24 hours/)
  assert.doesNotMatch(s.text, /%/)
  assert.equal(s.action, null)
  assert.match(abCompareStory({ a_total_tokens: 5, b_total_tokens: 0, savings_pct: -400 }).text, /No run used the passthrough/)
})

test('compare runs: fewer, more or equal tokens in the compressed variant', () => {
  assert.match(abCompareStory({ a_total_tokens: 600, b_total_tokens: 1000, savings_pct: 40 }).text, /A used 600 output tokens and B used 1,000: the compressed variant used 40% fewer output tokens/)
  assert.match(abCompareStory({ a_total_tokens: 1500, b_total_tokens: 1000, savings_pct: -50 }).text, /used 50% more output tokens/)
  assert.match(abCompareStory({ a_total_tokens: 10, b_total_tokens: 10, savings_pct: 0 }).text, /same output tokens/)
  assert.equal(abCompareStory(null), null)
})
