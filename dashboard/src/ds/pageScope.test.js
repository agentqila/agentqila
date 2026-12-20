import test from 'node:test'
import assert from 'node:assert/strict'
import { pageScope, scopeQuery, withScopeQuery, runLinks, firingRunIds, scopedMissText, securityScoped, isScoped, scopeWhat, RUNS_LISTED, SCOPE_VIEWS } from './pageScope.js'
import { supports } from './scope.js'

const R1 = '00000000-0000-4000-8000-000000000001'
const R2 = '00000000-0000-4000-8000-000000000002'
const P = s => new URLSearchParams(s)

test('pageScope honours run, runs, session and overall; namespace and agent fall back to overall', () => {
  assert.equal(pageScope(P(`run=${R1}`)).kind, 'run')
  assert.equal(pageScope(P(`runs=${R1},${R2}`)).kind, 'runs')
  assert.equal(pageScope(P('session=abc-1')).kind, 'session')
  assert.equal(pageScope(P('namespace=ns1&range=30d')).kind, 'overall')
  assert.equal(pageScope(P('namespace=ns1&range=30d')).range, '30d')
  assert.equal(pageScope(P('agent=x')).kind, 'overall')
  assert.equal(pageScope(P('run=not-an-id')).kind, 'overall')
})

test('scopeQuery is empty for overall, so overall reads stay byte-for-byte as they were', () => {
  assert.equal(scopeQuery(pageScope(P('range=24h'))), '')
  assert.equal(withScopeQuery('/api/safety', pageScope(P(''))), '/api/safety')
  assert.equal(scopeQuery(pageScope(P(`run=${R1}`))), `run=${R1}`)
  assert.equal(scopeQuery(pageScope(P('session=s1'))), 'session=s1')
  assert.equal(withScopeQuery('/api/rules/firings?limit=100', pageScope(P(`runs=${R1},${R2}`))), `/api/rules/firings?limit=100&runs=${encodeURIComponent(R1 + ',' + R2)}`)
  assert.equal(withScopeQuery('/api/safety', pageScope(P('session=s1'))), '/api/safety?session=s1')
})

test('scoped reads never carry the time range (a run or session is read over its whole life)', () => {
  assert.ok(!scopeQuery(pageScope(P(`run=${R1}&range=30d`))).includes('range'))
})

test('isScoped / scopeWhat', () => {
  assert.equal(isScoped(pageScope(P('session=s1'))), true)
  assert.equal(isScoped(pageScope(P(''))), false)
  assert.equal(scopeWhat(pageScope(P('session=s1'))), 'this Session ID')
  assert.equal(scopeWhat(pageScope(P(''))), 'overall')
})

test('the borrowed view id supports exactly run, runs, session, overall', () => {
  for (const v of Object.values(SCOPE_VIEWS)) {
    for (const k of ['run', 'runs', 'session', 'overall']) assert.ok(supports(v, k), `${v} ${k}`)
    assert.ok(!supports(v, 'agent'))
  }
})

test('runLinks caps at 50 and states the counts', () => {
  assert.equal(RUNS_LISTED, 50)
  const ids = Array.from({ length: 60 }, (_, i) => `id${i}`)
  const l = runLinks(ids, 80)
  assert.equal(l.links.length, 50); assert.match(l.note, /Showing 50 of 80 runs/)
  assert.equal(l.links[0].to, '/runs/id0')
  assert.match(runLinks([R1, R1], 1).note, /All 1 run behind/)
  assert.equal(runLinks([], 0).note, '')
})

test('firingRunIds uses the root run, then the run, and skips firings with no run', () => {
  assert.deepEqual(firingRunIds([{ root_run_id: R1, run_id: R2 }, { run_id: R2 }, { run_id: null }, { root_run_id: R1 }]), [R1, R2])
})

test('scopedMissText separates not-found from a failure', () => {
  assert.match(scopedMissText('session', 'run or session not found'), /No Session ID with this id/)
  assert.match(scopedMissText('run', 'boom', 'safety'), /Could not load safety for this run: boom/)
})

test('securityScoped: figures come from the answer; coverage says how many runs have rows', () => {
  const v = securityScoped({ total_pii: 3, total_secrets: 1, blocks: 1, guardrail_count: 1, guardrail_events: [{ rule_name: 'x', run_id: R1 }],
    scope: { runs_in_scope: 3, runs_with_rows: 2, runs: [{ run_id: R1, pii: 2, secrets: 1, blocks: 0, guardrails: 0 }, { run_id: R2, pii: 1, secrets: 0, blocks: 1, guardrails: 1 }] } },
  { total_scanned: 5, total_blocked: 1, avg_safety_score: 0.8 })
  assert.equal(v.pii, 3); assert.equal(v.blocked, 1); assert.equal(v.runs.length, 2)
  assert.match(v.coverage, /2 of 3 runs/); assert.match(v.coverage, /without a run id cannot be placed/)
  assert.equal(v.moderation.scanned, 5); assert.equal(v.list.links[1].to, `/runs/${R2}`)
  assert.match(v.list.note, /All 2 runs/)
})
test('securityScoped of nothing is empty, never invented', () => {
  const v = securityScoped(null, null)
  assert.equal(v.pii, 0); assert.deepEqual(v.runs, []); assert.equal(v.moderation, null); assert.equal(v.coverage, '')
})
