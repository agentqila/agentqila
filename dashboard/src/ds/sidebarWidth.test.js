import test from 'node:test'
import assert from 'node:assert/strict'
import { clampWidth, maxFor, widthAfterKey, parseSaved, SIDEBAR_MIN, SIDEBAR_MAX } from './sidebarWidth.js'

test('clamp holds the limits and survives junk', () => {
  assert.equal(clampWidth(100), SIDEBAR_MIN)
  assert.equal(clampWidth(900), SIDEBAR_MAX)
  assert.equal(clampWidth(300.4), 300)
  assert.equal(clampWidth('x'), SIDEBAR_MIN)
  assert.equal(clampWidth(400, 300), 300)
})
test('maxFor follows the window but stays within the limits', () => {
  assert.equal(maxFor(2000), SIDEBAR_MAX)
  assert.equal(maxFor(500), 300)
  assert.equal(maxFor(100), SIDEBAR_MIN)
  assert.equal(maxFor(undefined), SIDEBAR_MAX)
})
test('keys: arrows step 16, Home and End jump, others ignored', () => {
  assert.equal(widthAfterKey(248, 'ArrowRight'), 264)
  assert.equal(widthAfterKey(248, 'ArrowLeft'), 232)
  assert.equal(widthAfterKey(224, 'ArrowLeft'), SIDEBAR_MIN)
  assert.equal(widthAfterKey(470, 'ArrowRight'), SIDEBAR_MAX)
  assert.equal(widthAfterKey(300, 'Home'), SIDEBAR_MIN)
  assert.equal(widthAfterKey(300, 'End'), SIDEBAR_MAX)
  assert.equal(widthAfterKey(300, 'End', 400), 400)
  assert.equal(widthAfterKey(300, 'a'), null)
})
test('saved value: parsed, clamped, default on junk', () => {
  assert.equal(parseSaved('300', 248), 300)
  assert.equal(parseSaved('9999', 248), SIDEBAR_MAX)
  assert.equal(parseSaved('abc', 248), 248)
  assert.equal(parseSaved(null, 248), 248)
  assert.equal(parseSaved('300', 248, 280), 280)
})
