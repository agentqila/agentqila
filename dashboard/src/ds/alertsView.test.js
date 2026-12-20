import test from 'node:test'
import assert from 'node:assert/strict'
import { outcomeWord, channelRows, deliveryRows, failedTests } from './alertsView.js'

test('alerts: outcomes read as words', () => {
  assert.equal(outcomeWord('done').word, 'Delivered')
  assert.deepEqual([outcomeWord('failed: HTTP 500').word, outcomeWord('failed: HTTP 500').detail], ['Failed', 'HTTP 500'])
  assert.equal(outcomeWord('pending').word, 'Pending')
  assert.equal(outcomeWord('skipped: unknown channel').word, 'Skipped')
  assert.equal(outcomeWord(undefined).word, 'Unknown')
})

test('alerts: channel rows show the masked target and never a secret field', () => {
  const rows = channelRows({ channels: [
    { id: 'ops', kind: 'webhook', config: { url: 'https://hooks.example/…', format: 'slack', headers: ['X-Key'] }, source: 'db' },
    { id: 'sl', kind: 'statusline', config: {}, source: 'config' }] })
  assert.equal(rows[0].target, 'https://hooks.example/… (slack)')
  assert.equal(rows[0].testable, true)
  assert.equal(rows[1].testable, false)
  assert.deepEqual(channelRows(null), [])
})

test('alerts: a channel is testable only where the server said can_test (an older server without the field keeps it)', () => {
  const rows = channelRows({ channels: [
    { id: 'mine', kind: 'webhook', config: {}, can_test: true }, { id: 'org', kind: 'webhook', config: {}, can_test: false },
    { id: 'old', kind: 'webhook', config: {} }] })
  assert.deepEqual(rows.map((r) => r.canTest), [true, false, true])
})

test('alerts: delivery rows come from rule firings, one per notify action', () => {
  const rows = deliveryRows([
    { id: 1, created_at: 't', rule_name: 'loop', trigger: 'turn', outcome: 'done', actions: [{ channel: 'ops', outcome: 'done' }, { channel: 'desk', outcome: 'failed: timeout' }] },
    { id: 2, created_at: 't2', rule_id: 'r2', outcome: 'done', actions: [{ type: 'block' }] }])
  assert.equal(rows.length, 3)
  assert.equal(rows[1].tone, 'bad')
  assert.equal(rows[2].channel, '-')
  assert.equal(failedTests({ a: { ok: false }, b: { ok: true } }), 1)
})

test('alerts: a delivery row names the run behind it (root run, else the run, else none)', () => {
  const rows = deliveryRows([
    { id: 1, rule_id: 'a', root_run_id: 'r-root', run_id: 'r-sub', outcome: 'done', actions: [{ channel: 'ops', outcome: 'done' }] },
    { id: 2, rule_id: 'b', run_id: 'r2', outcome: 'done', actions: [] },
    { id: 3, rule_id: 'c', outcome: 'done', actions: [] }])
  assert.deepEqual(rows.map((r) => r.runId), ['r-root', 'r2', ''])
})
