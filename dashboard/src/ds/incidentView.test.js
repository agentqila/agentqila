import test from 'node:test'
import assert from 'node:assert/strict'
import { runParam, timelineFromGuard, touchedFromRun, headerFromRun, recommendedSteps, INCIDENT_STATUSES, STATUS_LEGEND } from './incidentView.js'

const U = '0f7e9a3c-1111-4222-8333-444455556666'

test('runParam accepts only a uuid', () => {
  assert.equal(runParam(U.toUpperCase()), U)
  assert.equal(runParam('nope'), '')
  assert.equal(runParam(null), '')
})

test('timelineFromGuard: words, order, never colour only', () => {
  const t = timelineFromGuard({ events: [
    { created_at: '2026-10-31T09:12:00Z', kind: 'stopped', action: 'block', message: 'Stopped' },
    { created_at: '2026-10-31T08:58:00Z', kind: 'session_usd', action: 'warn', message: 'Spend rate high' },
    { created_at: '2026-10-31T09:01:00Z', kind: 'x', action: 'block', message: '' },
  ] })
  assert.deepEqual(t.map((r) => r.word), ['Warning', 'Denied', 'Stop'])
  assert.equal(t[0].t, '08:58')
  assert.equal(t[1].text, 'x block')
  assert.deepEqual(timelineFromGuard(null), [])
})

test('touchedFromRun: agents then tools and servers by calls', () => {
  const rows = touchedFromRun(
    [{ name: 'promo-tester', kind: 'main', model: 'm', status: 'done' }, { agent_type: 'Explore', kind: 'subagent' }],
    [{ group: 'tool', name: 'Read', calls: 3, errors: 0 }, { group: 'tool', name: 'Read', calls: 2, errors: 1 }, { group: 'server', server: 'mail', calls: 9, errors: 0 }, { group: 'other', name: 'z', calls: 99 }])
  assert.equal(rows[0].name, 'promo-tester')
  assert.equal(rows[1].name, 'Explore')
  assert.deepEqual(rows.slice(2).map((r) => [r.kind, r.name, r.detail]), [['MCP server', 'mail', '9 calls'], ['Tool', 'Read', '5 calls, 1 failed']])
})

test('headerFromRun', () => {
  assert.equal(headerFromRun(null, null), null)
  const h = headerFromRun({ run: { title: 't', client: 'c', started_at: 's', agent_name: 'a' } }, { stopped: true, warnings: 2, blocks: 1 })
  assert.deepEqual([h.title, h.stopped, h.warnings, h.blocks], ['t', true, 2, 1])
})

test('recommendedSteps: permission-aware and honest', () => {
  const adm = recommendedSteps({ role: 'admin', runId: U })
  assert.deepEqual(adm.map((s) => s.id), ['pause', 'revoke', 'rule', 'fix', 'export'])
  assert.equal(adm.find((s) => s.id === 'rule').reason, '')
  assert.equal(adm.find((s) => s.id === 'fix').to, `/runs/${U}/replay`)
  assert.ok(adm.find((s) => s.id === 'pause').reason)
  assert.match(adm.find((s) => s.id === 'revoke').reason, /not record which grant/)
  const op = recommendedSteps({ role: 'operator', runId: '' })
  assert.match(op.find((s) => s.id === 'rule').reason, /manage privilege/)
  assert.match(op.find((s) => s.id === 'revoke').reason, /manage privilege/)
  assert.match(op.find((s) => s.id === 'fix').reason, /run/)
  assert.ok(adm.filter((s) => s.confirm).map((s) => s.id).join() === 'pause,revoke')
})

test('statuses and legend', () => {
  assert.deepEqual(INCIDENT_STATUSES.map((s) => s.label), ['Open', 'Contained', 'Resolved'])
  assert.match(STATUS_LEGEND, /Contained = stopped/)
})
