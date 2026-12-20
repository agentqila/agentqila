import test from 'node:test'
import assert from 'node:assert/strict'
import { hallucinationText, HEURISTIC_NOTE, HALLUCINATION_NOTE, NOT_MEASURED } from './evalHonesty.js'
import { PAGE_WHY } from './pageWhy.js'

test('a missing hallucination score reads "not measured", never 0', () => {
  for (const v of [null, undefined, NaN, '0', {}]) assert.equal(hallucinationText(v), NOT_MEASURED)
  assert.equal(hallucinationText(0), '0 / 100')
  assert.equal(hallucinationText(0.874), '87 / 100')
})

test('the notes say plainly what the scores are', () => {
  assert.match(HEURISTIC_NOTE, /word-overlap heuristics/)
  assert.match(HEURISTIC_NOTE, /not a check that the answer is correct/)
  assert.match(HALLUCINATION_NOTE, /not measured/)
  assert.doesNotMatch(HEURISTIC_NOTE + HALLUCINATION_NOTE, /something went wrong/i)
})

test('the page notes keep the wording the walkthrough relies on', () => {
  for (const p of ['/evaluation', '/quality']) assert.doesNotMatch(JSON.stringify(PAGE_WHY[p] || {}), /heuristic|something went wrong/i)
})
