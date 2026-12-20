import test from 'node:test'
import assert from 'node:assert/strict'
import { recordAlert, getAlerts, unreadCount, markAllRead, clearAlerts, worstUnread, ago, MAX_ALERTS, _resetAlertLog } from './alertLog.js'

test('alert log: records newest first, counts unread, marks read, clears', () => {
  _resetAlertLog()
  assert.equal(recordAlert({ message: '   ' }), null)
  recordAlert({ message: 'saved', type: 'success' }, 1000)
  recordAlert({ message: 'boom', type: 'error' }, 2000)
  assert.deepEqual(getAlerts().map(a => a.message), ['boom', 'saved'])
  assert.equal(unreadCount(), 2)
  assert.equal(worstUnread(), 'error')
  markAllRead()
  assert.equal(unreadCount(), 0)
  assert.equal(worstUnread(), null)
  clearAlerts()
  assert.equal(getAlerts().length, 0)
})
test('alert log: unknown types become info and the log is capped', () => {
  _resetAlertLog()
  assert.equal(recordAlert({ message: 'x', type: 'weird' }).type, 'info')
  for (let i = 0; i < MAX_ALERTS + 10; i++) recordAlert({ message: `m${i}` })
  assert.equal(getAlerts().length, MAX_ALERTS)
})
test('alert log: ago wording', () => {
  assert.equal(ago(1000, 2000), 'just now')
  assert.equal(ago(0, 5 * 60000), '5 min ago')
  assert.equal(ago(0, 2 * 3600000), '2 h ago')
})
