import test from 'node:test'
import assert from 'node:assert/strict'
import { clampZoom, stepZoom, wheelZoom, autoZoom, scrollAfterZoom, panBounds, clampPan, isDrag, zoomKey, parseZoom, ZOOM_MIN, ZOOM_MAX } from './graphZoom.js'

test('clamp holds 40% to 250% and survives junk', () => {
  assert.equal(clampZoom(0.1), ZOOM_MIN)
  assert.equal(clampZoom(9), ZOOM_MAX)
  assert.equal(clampZoom('x'), 1)
  assert.equal(clampZoom(1.234), 1.23)
})
test('steps are 15% and stop at the limits', () => {
  assert.equal(stepZoom(1, 1), 1.15)
  assert.equal(stepZoom(1, -1), 0.87)
  assert.equal(stepZoom(ZOOM_MAX, 1), ZOOM_MAX)
  assert.equal(stepZoom(ZOOM_MIN, -1), ZOOM_MIN)
})
test('wheel: up zooms in, down zooms out, zero and junk do nothing', () => {
  assert.ok(wheelZoom(1, -100) > 1)
  assert.ok(wheelZoom(1, 100) < 1)
  assert.equal(wheelZoom(1, 0), 1)
  assert.equal(wheelZoom(1, NaN), 1)
})
test('auto zoom fits the card but never drops below the baseline', () => {
  assert.equal(autoZoom(2000, 1000), 2)
  assert.equal(autoZoom(600, 1000), 1)
  assert.equal(autoZoom(0, 1000), 1)
  assert.equal(autoZoom(9000, 1000), ZOOM_MAX)
})
test('zooming keeps the point under the pointer still', () => {
  assert.equal(scrollAfterZoom(0, 100, 1, 2), 100)
  assert.equal(scrollAfterZoom(200, 100, 1, 0.5), 50)
  assert.equal(scrollAfterZoom(10, 0, 2, 1), 5)
  assert.equal(scrollAfterZoom(5, 100, 0, 2), 5)
})
test('pan bounds', () => {
  assert.deepEqual(panBounds(1500, 1000), { min: 0, max: 500 })
  assert.deepEqual(panBounds(800, 1000), { min: 0, max: 0 })
  assert.equal(clampPan(900, 1500, 1000), 500)
  assert.equal(clampPan(-5, 1500, 1000), 0)
})
test('a press is a drag only past 4px; keys; saved value', () => {
  assert.equal(isDrag(3, 0), false)
  assert.equal(isDrag(3, 3), true)
  assert.equal(zoomKey('+'), 'in'); assert.equal(zoomKey('-'), 'out'); assert.equal(zoomKey('0'), 'reset'); assert.equal(zoomKey('a'), null)
  assert.equal(parseZoom('1.5'), 1.5); assert.equal(parseZoom('fit'), null); assert.equal(parseZoom('9'), ZOOM_MAX); assert.equal(parseZoom(null), null)
})
