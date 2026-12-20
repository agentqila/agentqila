import test from 'node:test'
import assert from 'node:assert/strict'
import { MINUTES, DEFAULT_MINUTES, cleanMinutes, staleUrl, agoText, summaryText, rowText, rows, noteText, NOT_A_VERDICT } from './staleAgents.js'

const D = {
  minutes: 5, count: 2, truncated: false,
  runs: [
    { run_id: 'aaa-1', client: 'claude-code', client_label: 'Claude Code', idle_s: 420, tool_in_flight: 'Bash' },
    { run_id: 'bbb-2', client: 'codex', idle_s: 3900, tool_in_flight: null },
  ],
}

test('minutes are one of the offered values, else the default', () => {
  assert.deepEqual(MINUTES, [5, 10, 15, 25])
  assert.equal(cleanMinutes('10'), 10)
  assert.equal(cleanMinutes(7), DEFAULT_MINUTES)
  assert.equal(cleanMinutes(30), DEFAULT_MINUTES)  // above the reaper's 30 min: not offered
  assert.equal(cleanMinutes(null), 5)
  assert.equal(staleUrl(15), '/api/runs/stale?minutes=15')
  assert.equal(staleUrl('x'), '/api/runs/stale?minutes=5')
  assert.equal(staleUrl(10, 'codex'), '/api/runs/stale?minutes=10&clients=codex')
  assert.equal(staleUrl(5, ''), '/api/runs/stale?minutes=5')
})

test('time words', () => {
  assert.equal(agoText(420), '7 min ago')
  assert.equal(agoText(3900), '1 h 5 min ago')
  assert.equal(agoText(7200), '2 h ago')
  assert.equal(agoText(20), 'under a minute ago')
  assert.equal(agoText(null), '—')
  assert.equal(agoText(-3), '—')
})

test('summary names the count and the quiet time; none says so', () => {
  assert.equal(summaryText(D), '2 open runs with no activity for 5+ min')
  assert.equal(summaryText({ minutes: 10, count: 1, runs: [] }), '1 open run with no activity for 10+ min')
  assert.equal(summaryText({ minutes: 5, count: 50, truncated: true }), '50+ open runs with no activity for 5+ min')
  assert.equal(summaryText({ minutes: 5, count: 0 }), 'No open run is quiet (no activity for 5+ min)')
  assert.equal(summaryText(null), 'No open run is quiet (no activity for 5+ min)')
})

test('a row shows client, last event time and the tool in flight', () => {
  assert.equal(rowText(D.runs[0]), 'Claude Code · last activity 7 min ago · Bash in flight')
  assert.equal(rowText(D.runs[1]), 'Codex · last activity 1 h 5 min ago')
  assert.equal(rows(D)[0].href, '/runs/aaa-1')
})

test('the wording never calls a run dead or crashed, and the note says the proxy cannot tell', () => {
  const all = [summaryText(D), summaryText({ count: 0 }), ...D.runs.map(rowText), noteText(D), noteText(null), NOT_A_VERDICT].join(' ').toLowerCase()
  for (const w of ['dead', 'crash', 'died', 'killed', 'hung']) assert.ok(!all.includes(w), w)
  assert.match(noteText(null), /cannot tell a finished run from one that stopped/)
})

test('a read that timed out says so, never "no quiet run"', () => {
  const d = { available: false, timed_out: true, reason: 'this read took longer than the dashboard allows (10 s) and was stopped', count: 0, runs: [] }
  assert.match(summaryText(d), /not available/)
  assert.match(summaryText(d), /stopped/)
  assert.doesNotMatch(summaryText(d), /No open run is quiet/)
})
