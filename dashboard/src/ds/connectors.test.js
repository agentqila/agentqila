import test from 'node:test'
import assert from 'node:assert/strict'
import { ago, connectorStatus, countText, createBody, editPatch, hostProblem, mirrorLabels, mirrorText, noteList, rangeProblem,
  secretRefProblem, span, stamp, syncMessage } from './connectors.js'

test('a connector status is one of the four, otherwise never', () => {
  assert.deepEqual(['ok', 'stale', 'error', 'never', 'x', undefined].map(s => connectorStatus({ status: s })), ['ok', 'stale', 'error', 'never', 'never', 'never'])
  assert.equal(connectorStatus(null), 'never')
})

test('ago, stamp and span', () => {
  const now = Date.parse('2026-10-21T12:00:00Z')
  assert.equal(ago(null, now), 'never')
  assert.equal(ago('2026-10-21T11:59:40Z', now), 'just now')
  assert.equal(ago('2026-10-21T11:55:00Z', now), '5 min ago')
  assert.equal(ago('2026-10-21T09:00:00Z', now), '3 h ago')
  assert.equal(ago('2026-10-19T12:00:00Z', now), '2 d ago')
  assert.equal(stamp('2026-10-21T10:05:33+00:00'), '2026-10-21 10:05')
  assert.equal(stamp(null), '—')
  assert.deepEqual([300, 7200, 86400, 90, 0].map(span), ['5 min', '2 h', '1 d', '90 s', '—'])
})

test('the host must be https with no path', () => {
  assert.equal(hostProblem('https://adb-1.azuredatabricks.net'), '')
  assert.equal(hostProblem('https://adb-1.azuredatabricks.net/'), '')
  assert.notEqual(hostProblem('http://adb-1.azuredatabricks.net'), '')
  assert.notEqual(hostProblem('https://adb-1.azuredatabricks.net/api'), '')
  assert.notEqual(hostProblem(''), '')
})

test('only a reference passes for the secret; a pasted value is caught', () => {
  assert.equal(secretRefProblem('env:CC_DBX_LAKE'), '')
  assert.equal(secretRefProblem('file:/run/secrets/dbx'), '')
  assert.notEqual(secretRefProblem('env:HOME'), '')
  assert.notEqual(secretRefProblem('dapi0123456789abcdef'), '')
  assert.notEqual(secretRefProblem(''), '')
})

test('range checks and the bodies sent', () => {
  assert.equal(rangeProblem('Interval', 300, [60, 86400]), '')
  assert.notEqual(rangeProblem('Interval', 59, [60, 86400]), '')
  assert.notEqual(rangeProblem('Interval', '1.5', [60, 86400]), '')
  assert.notEqual(rangeProblem('Interval', '', [60, 86400]), '')
  assert.deepEqual(createBody({ name: ' Lake ', host: 'https://h.net/', client_id: ' c ', client_secret_ref: 'env:CC_DBX_A', sync_interval_s: '600', sync_deadline_s: '' }),
    { name: 'Lake', host: 'https://h.net', client_id: 'c', client_secret_ref: 'env:CC_DBX_A', sync_interval_s: 600 })
  const c = { enabled: true, sync_interval_s: 300, sync_deadline_s: 1800 }
  assert.deepEqual(editPatch(c, { enabled: true, sync_interval_s: '300', sync_deadline_s: '1800' }), {})
  assert.deepEqual(editPatch(c, { enabled: false, sync_interval_s: '600', sync_deadline_s: '1800' }), { enabled: false, sync_interval_s: 600 })
})

test('run counts, notes and the sync message', () => {
  assert.equal(countText({ nodes_added: 3, nodes_changed: 1 }, 'nodes'), '+3 ~1 -0')
  assert.equal(countText(null, 'grants'), '+0 ~0 -0')
  assert.deepEqual(noteList('tags_unavailable=1,unsupported_type=2'), [{ note: 'tags_unavailable', count: 1 }, { note: 'unsupported_type', count: 2 }])
  assert.deepEqual(noteList(null), [])
  assert.deepEqual(noteList('odd'), [{ note: 'odd', count: 1 }])
  assert.match(syncMessage({ outcome: 'ok' }), /up to date/)
  assert.match(syncMessage({ outcome: 'error', error_code: 'auth' }), /failed \(auth\)/)
  assert.match(syncMessage({ outcome: 'stale', error_code: 'deadline' }), /\(deadline\)/)
})

test('the explorer badge text and labels', () => {
  assert.equal(mirrorText(null), '')
  assert.equal(mirrorText({ mirrored_at: '2026-10-21T10:05:33+00:00', labels: [] }), 'mirrored from Databricks · 2026-10-21 10:05')
  assert.equal(mirrorText({ mirrored_at: null, status: 'stale' }), 'mirrored from Databricks (stale)')
  assert.equal(mirrorText({ mirrored_at: '2026-10-21T10:05:33+00:00', owner: 'data-eng', comment: 'x' }),
    'mirrored from Databricks · owner data-eng · 2026-10-21 10:05')
  assert.equal(mirrorText({ owner: 7 }), 'mirrored from Databricks')
  assert.deepEqual(mirrorLabels({ labels: ['pii', 3] }), ['pii'])
  assert.deepEqual(mirrorLabels(undefined), [])
})
