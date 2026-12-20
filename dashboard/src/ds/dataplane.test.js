import test from 'node:test'
import assert from 'node:assert/strict'
import { ageText, keyFpText, keyLabel, mismatchText, replicaRows, stateBadge, summary, versionsText } from './dataplane.js'

const live = over => ({ replica_id: 'px_0123456789abcdef', live: true, ready: true, key_mismatch: [], snapshot_versions: {},
  key_fps: {}, ...over })

test('stateBadge: silent is stale, differing keys are an error, then ready or not', () => {
  assert.deepEqual(stateBadge(live({ live: false })), { status: 'stale', label: 'Silent' })
  assert.deepEqual(stateBadge(live({ key_mismatch: ['single_use'] })), { status: 'error', label: 'Keys differ' })
  assert.deepEqual(stateBadge(live()), { status: 'ok', label: 'Ready' })
  assert.deepEqual(stateBadge(live({ ready: false })), { status: 'warning', label: 'Not ready' })
  assert.deepEqual(stateBadge(null), { status: 'stale', label: 'Silent' })
})

test('ageText and versionsText', () => {
  assert.equal(ageText(null), '—')
  assert.equal(ageText(0.5), '0.5 s ago')
  assert.equal(ageText(42), '42 s ago')
  assert.equal(ageText(125), '2 min ago')
  assert.equal(ageText(7300), '2 h ago')
  assert.equal(ageText(200000), '2 d ago')
  assert.equal(versionsText({ rules: 2, catalog: 7 }), 'catalog 7, rules 2')
  assert.equal(versionsText({}), '—')
})

test('key fingerprints and the mismatch line name keys, never a value of a key', () => {
  assert.equal(keyLabel('single_use'), 'Single-use key')
  assert.equal(keyLabel('other'), 'other')
  assert.equal(keyFpText({ single_use: 'bbbbbbbb', checkpoint: 'aaaaaaaa' }), 'Checkpoint key aaaaaaaa · Single-use key bbbbbbbb')
  assert.equal(mismatchText(live()), '')
  assert.match(mismatchText(live({ key_mismatch: ['checkpoint', 'single_use'] })), /Checkpoint key, Single-use key/)
})

test('replicaRows shapes rows; summary counts live, not ready and differing', () => {
  const data = { replicas: [live({ snapshot_versions: { catalog: 3 } }), live({ replica_id: 'px_b', ready: false, key_mismatch: ['vault'] }),
    live({ replica_id: 'px_c', live: false })] }
  const rows = replicaRows(data)
  assert.equal(rows[0].short, 'px_0123456789a')
  assert.equal(rows[0].versions, 'catalog 3')
  assert.equal(rows[2].state, 'silent')
  assert.equal(summary(data), '2 live of 3 listed, 1 not ready, 1 with differing keys.')
  assert.equal(summary({ replicas: [] }), 'No replica has reported yet.')
  assert.deepEqual(replicaRows(null), [])
})
