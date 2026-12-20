import test from 'node:test'
import assert from 'node:assert/strict'
import { parseScope, scopeParams, withScope, scopeUrl, widen, toggleRun, crumbs, scopeSummary, runScope, runsScope, overallScope, agentScope, supports, sampleNote, rangeHours, rangeDays, MAX_SELECTED_RUNS, sessionScope, isSessionScoped, isLifetimeScoped, isSessionId } from './scope.js'

const A = '11111111-1111-4111-8111-111111111111'
const B = '22222222-2222-4222-8222-222222222222'
const P = s => new URLSearchParams(s)

test('parse: run, runs, namespace, agent, overall, with precedence', () => {
  assert.equal(parseScope(P(`run=${A}`)).kind, 'run')
  assert.equal(parseScope(P(`runs=${A},${B}`)).kind, 'runs')
  assert.equal(parseScope(P(`runs=${A}`)).kind, 'run')
  assert.equal(parseScope(P(`run=${A}&runs=${B}&namespace=x`)).runId, A)
  assert.equal(parseScope(P('namespace=n1&agent=a')).kind, 'namespace')
  assert.equal(parseScope(P('agent=claude-code')).agent, 'claude-code')
  assert.equal(parseScope(P('')).kind, 'overall')
})
test('parse drops bad ids and bad ranges, never guesses', () => {
  assert.equal(parseScope(P('run=nope')).kind, 'overall')
  assert.deepEqual(parseScope(P(`runs=bad,${A},${A}`)).runIds, [A])
  assert.equal(parseScope(P('range=9y')).range, '7d')
  assert.equal(parseScope(P('range=30d')).range, '30d')
  assert.equal(parseScope(P('window=24h')).range, '24h')
  const many = Array.from({ length: 30 }, (_, i) => `${String(i).padStart(8, '0')}-1111-4111-8111-111111111111`).join(',')
  assert.equal(parseScope(P(`runs=${many}`)).runIds.length, MAX_SELECTED_RUNS)
})
test('serialise and URL round trip', () => {
  for (const s of [runScope(A), runsScope([A, B], '30d'), overallScope('24h'), agentScope('cursor', '30d'), { ...overallScope('7d'), kind: 'namespace', namespace: 'ns1' }]) {
    const back = parseScope(scopeParams(s))
    assert.equal(back.kind, s.kind); assert.deepEqual(back.runIds, s.runIds); assert.equal(back.agent, s.agent); assert.equal(back.namespace, s.namespace)
    if (s.kind !== 'run' && s.kind !== 'runs') assert.equal(back.range, s.range)
  }
  assert.equal(scopeUrl('/topology', runScope(A)), `/topology?run=${A}`)
  assert.equal(scopeUrl('/lineage', overallScope('30d')), '/lineage?range=30d')
  assert.equal(scopeUrl('/runs/x', runScope(A), { tab: 'trace' }), `/runs/x?run=${A}&tab=trace`)
})
test('withScope keeps other params and replaces scope params', () => {
  const p = withScope(P(`tab=a2a&run=${A}&window=7d&metric=cost`), overallScope('30d'))
  assert.equal(p.get('tab'), 'a2a'); assert.equal(p.get('metric'), 'cost'); assert.equal(p.get('range'), '30d')
  assert.equal(p.get('run'), null); assert.equal(p.get('window'), null)
})
test('widen goes to overall and keeps the range', () => {
  assert.deepEqual(widen(runScope(A, '30d')), overallScope('30d'))
  assert.equal(widen(agentScope('x', '24h')).kind, 'overall')
})
test('toggleRun builds a selection and collapses to one run or overall', () => {
  let s = toggleRun(overallScope(), A)
  assert.equal(s.kind, 'run')
  s = toggleRun(s, B); assert.equal(s.kind, 'runs'); assert.deepEqual(s.runIds, [A, B])
  s = toggleRun(s, A); assert.equal(s.kind, 'run'); assert.equal(s.runId, B)
  s = toggleRun(s, B); assert.equal(s.kind, 'overall')
})
test('crumbs and summary', () => {
  assert.deepEqual(crumbs(overallScope('7d')).map(c => c.label), ['Overall (7 days)'])
  const c = crumbs(runScope(A), { runName: 'fix bug' })
  assert.deepEqual(c.map(x => x.label), ['Overall (7 days)', 'Run fix bug'])
  assert.equal(c[0].scope.kind, 'overall'); assert.equal(c[1].scope, null)
  assert.match(crumbs(runScope(A))[1].label, /11111111/)
  assert.match(scopeSummary(runsScope([A, B])), /2 selected runs/)
  assert.match(scopeSummary(overallScope('24h')), /All runs, last 24 hours/)
})
test('supports and hours', () => {
  assert.equal(supports('lineage', 'runs'), true)
  assert.equal(supports('lineage', 'session'), true)
  assert.equal(supports('topology', 'runs'), true)
  assert.equal(supports('datahandled', 'run'), false)
  assert.equal(rangeHours('30d'), 720)
})
test('sampleNote never presents a sample as the whole', () => {
  assert.equal(sampleNote(30, 120), 'Showing the 30 delegating runs with the most subagents of 120 in range.')
  assert.match(sampleNote(30, 30), /All 30/)
  assert.equal(sampleNote(0, 0), '')
})
test('rangeDays maps a range to whole days', () => {
  assert.deepEqual(['24h', '7d', '30d', 'zz'].map(rangeDays), [1, 7, 30, 7])
})

const S = 'a1b2c3d4-e5f6-4789-8abc-def012345678'
test('session: parse, precedence, bad ids dropped', () => {
  const sc = parseScope(P(`session=${S}&range=30d`))
  assert.equal(sc.kind, 'session'); assert.equal(sc.sessionId, S); assert.deepEqual(sc.runIds, [])
  assert.equal(parseScope(P(`run=${A}&session=${S}`)).kind, 'run')
  assert.equal(parseScope(P(`runs=${A},${B}&session=${S}`)).kind, 'runs')
  assert.equal(parseScope(P(`session=${S}&namespace=n&agent=a`)).kind, 'session')
  assert.equal(parseScope(P('session=../etc/passwd')).kind, 'overall')
  assert.equal(parseScope(P('session=a b')).kind, 'overall')
  assert.equal(parseScope(P(`session=${'x'.repeat(65)}`)).kind, 'overall')
  assert.equal(parseScope(P('session=')).kind, 'overall')
  assert.ok(isSessionId('sess-1.a_b:c') && !isSessionId(''))
})
test('session: params, withScope and URL round trip keep other params and drop the range', () => {
  const sc = sessionScope(S, '30d')
  assert.equal(scopeParams(sc).toString(), `session=${S}`)
  const back = parseScope(scopeParams(sc))
  assert.equal(back.kind, 'session'); assert.equal(back.sessionId, S)
  const w = withScope(P(`tab=x&run=${A}&range=24h`), sc)
  assert.equal(w.get('session'), S); assert.equal(w.get('tab'), 'x'); assert.equal(w.get('run'), null); assert.equal(w.get('range'), null)
  const w2 = withScope(w, overallScope('7d'))
  assert.equal(w2.get('session'), null); assert.equal(w2.get('range'), '7d')
  assert.equal(scopeUrl('/compression', sc), `/compression?session=${S}`)
  assert.equal(sessionScope('bad id').kind, 'overall')
})
test('session: crumbs, summary, widen, lifetime flags', () => {
  const sc = sessionScope(S, '30d')
  assert.deepEqual(crumbs(sc).map(c => c.label), ['Overall (30 days)', `Session ID ${S.slice(0, 8)}`])
  assert.equal(crumbs(sc, { sessionName: 'refactor auth' })[1].label, 'Session ID refactor auth')
  assert.equal(crumbs(sc)[0].scope.kind, 'overall'); assert.equal(widen(sc).range, '30d')
  assert.match(scopeSummary(sc), /Every run with this Session ID/)
  assert.ok(isSessionScoped(sc) && isLifetimeScoped(sc) && isLifetimeScoped(runScope(A)) && !isLifetimeScoped(overallScope()))
})
test('session is offered only by the views that can honour it', () => {
  assert.ok(supports('compression', 'session') && supports('compression', 'run') && supports('compression', 'runs'))
  for (const v of ['topology', 'heatmap', 'datahandled', 'toolgraph', 'default']) assert.ok(!supports(v, 'session'), v)
})
