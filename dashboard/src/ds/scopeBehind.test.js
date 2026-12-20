import test from 'node:test'
import assert from 'node:assert/strict'
import { pageScope, scopeQs, scopedUrl, behindRows, behindNote, silentRuns, scopeMiss, scopedWhat, isCounted, RUNS_LISTED, BEHIND } from './scopeBehind.js'

const R = '00000000-0000-4000-8000-000000000001'
const P = s => new URLSearchParams(s)

test('pageScope honours run, runs, session and overall; namespace and agent fall back to overall keeping the range', () => {
  assert.equal(pageScope(P(`run=${R}`)).kind, 'run')
  assert.equal(pageScope(P(`runs=${R},00000000-0000-4000-8000-000000000002`)).kind, 'runs')
  assert.equal(pageScope(P('session=abc-1')).kind, 'session')
  const n = pageScope(P('namespace=x&range=7d'))
  assert.equal(n.kind, 'overall'); assert.equal(n.range, '7d')
  assert.equal(pageScope(P('agent=a')).kind, 'overall')
  assert.equal(pageScope(P('')).range, '24h')
  assert.equal(pageScope(P(''), '7d').range, '7d')
})
test('scopeQs and scopedUrl: overall reads stay byte-for-byte, counted scopes add only run / runs / session', () => {
  const overall = pageScope(P('range=30d'))
  assert.equal(scopeQs(overall), ''); assert.equal(scopedUrl('/api/evaluation?range=30d', overall), '/api/evaluation?range=30d')
  const run = pageScope(P(`run=${R}`))
  assert.equal(scopeQs(run), `&run=${R}`)
  assert.equal(scopedUrl('/api/evaluation?range=24h', run), `/api/evaluation?range=24h&run=${R}`)
  assert.equal(scopedUrl('/api/stats', run), `/api/stats?run=${R}`)
  assert.equal(scopedUrl('/api/spans?limit=20', pageScope(P('session=s-1'))), '/api/spans?limit=20&session=s-1')
  assert.ok(!scopeQs(run).includes('range'), 'a run reads its whole life: no range param')
  assert.equal(isCounted(overall), false); assert.equal(isCounted(run), true)
})
test('behindRows: link, formatted facts, largest first as sent, capped at 50', () => {
  const rows = behindRows({ runs: [{ run_id: 'r1', title: 'first', client: 'claude-code', subagents: 1, scored: 2, avg_score: 0.7 }, { run_id: 'r2', scored: 1, avg_score: null }] }, 'evaluation')
  assert.deepEqual(rows.map(r => [r.id, r.to, r.count]), [['r1', '/runs/r1', 2], ['r2', '/runs/r2', 1]])
  assert.deepEqual(rows[0].cells.map(c => c.text), ['2', '0.700']); assert.equal(rows[1].cells[1].text, '—')
  const many = Array.from({ length: 80 }, (_, i) => ({ run_id: `r${i}`, calls: 1 }))
  assert.equal(behindRows({ runs: many }, 'usage').length, RUNS_LISTED)
  assert.deepEqual(behindRows(null, 'usage'), []); assert.deepEqual(behindRows({ runs: [{ run_id: 'x' }] }, 'nope'), [])
  assert.ok(Object.keys(BEHIND).every(k => BEHIND[k].cols.length >= 2))
})
test('behindNote states the counts', () => {
  assert.equal(behindNote(3, 3), 'All 3 runs behind these figures.')
  assert.equal(behindNote(1, 1), 'All 1 run behind these figures.')
  assert.match(behindNote(50, 80), /Showing the 50 runs with the most records of 80; the figures above include all 80/)
  assert.equal(behindNote(0, 0), '')
})
test('silentRuns counts the listed runs that recorded nothing, only when the whole list is shown', () => {
  assert.equal(silentRuns({ runs: [{ run_id: 'a', scored: 2 }, { run_id: 'b', scored: 0 }], runs_total: 2 }, 'evaluation'), 1)
  assert.equal(silentRuns({ runs: [{ run_id: 'a', scored: 0 }], runs_total: 9 }, 'evaluation'), 0)
})
test('scopeMiss separates not-found from a failure; scopedWhat names the scope', () => {
  assert.match(scopeMiss('session', 'HTTP 404: run or session not found'), /No Session ID with this id was found/)
  assert.match(scopeMiss('run', 'boom', 'evaluation'), /Could not load the evaluation for this run: boom/)
  assert.equal(scopedWhat('runs'), 'a few runs'); assert.equal(scopedWhat('session'), 'one Session ID')
})
