import test from 'node:test'
import assert from 'node:assert/strict'
import { reachRows, reachSummary, stepRows, fmtBytes, PART_INFO } from './reachView.js'

const data = {
  requests: 2, truncated: false,
  total: { bytes_before: 1000, bytes_after: 900 },
  compiler_scope: { bytes_before: 600, bytes_after: 500 },
  untouchable: { bytes_before: 400, bytes_after: 400 },
  parts: {
    tools: { bytes_before: 300, bytes_after: 300, tokens_before: 75, compiler_scope: false },
    system: { bytes_before: 100, bytes_after: 100, tokens_before: 25, compiler_scope: true },
    tool_results: { bytes_before: 500, bytes_after: 400, tokens_before: 125, compiler_scope: true },
  },
  steps: [{ name: 'json_toon', requests: 2, applied: 1, skipped: 1, saved_tokens: 20 }],
}

test('rows keep a fixed order, name the scope and share, and skip parts the server did not send', () => {
  const rows = reachRows(data)
  assert.deepEqual(rows.map(r => r.id), ['system', 'tool_results', 'tools'])
  assert.equal(rows[1].savedPct, 20)
  assert.equal(rows[1].share, 50)
  assert.equal(rows[2].touchable, false)
  assert.ok(Object.values(PART_INFO).every(p => p.label && p.hint))
  assert.deepEqual(reachRows(null), [])
})

test('the summary is the compiler-scope share, or nothing without requests', () => {
  assert.deepEqual(reachSummary(data), { requests: 2, touchableBytes: 600, untouchableBytes: 400, share: 60, savedInScope: 16.7, truncated: false, coverage: '' })
  assert.equal(reachSummary({ requests: 0 }), null)
  assert.equal(reachSummary(null), null)
})

test('steps and byte sizes are formatted, never computed', () => {
  assert.deepEqual(stepRows(data), [{ name: 'json toon', requests: 2, applied: 1, skipped: 1, saved: 20 }])
  assert.equal(fmtBytes(1500), '1.5 kB')
  assert.equal(fmtBytes(12), '12 B')
  assert.equal(fmtBytes(2.5e6), '2.5 MB')
})

test('reach prints how many of the window\'s requests it covers', () => {
  const s = reachSummary({ requests: 2533, window_requests: 45592, compiler_scope: { bytes_before: 10, bytes_after: 5 }, untouchable: { bytes_before: 10 } })
  assert.equal(s.coverage, '2,533 of 45,592 requests')
  assert.equal(reachSummary({ requests: 3, compiler_scope: {}, untouchable: {} }).coverage, '')
})
