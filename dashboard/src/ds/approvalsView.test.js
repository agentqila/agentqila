import test from 'node:test'
import assert from 'node:assert/strict'
import { approvalsPanelModel, readPendingApprovals, approvalIdParam } from './approvalsView.js'
import {
  statusInfo, buttonsFor, chipCounts, byChip, emptyState, changeError, checkDialog, twoKeyModel, listUrl, DEFINITIONS, ACTIONS, eventLine, fmtTime,
} from './approvalsView.js'

test('every status has words and the four terms are defined', () => {
  for (const s of ['pending_review', 'in_workflow', 'changes_requested', 'approved', 'rejected', 'withdrawn', 'revoked']) assert.ok(statusInfo(s).label && statusInfo(s).help, s)
  assert.equal(statusInfo('zzz').label, 'zzz')
  assert.deepEqual(Object.keys(DEFINITIONS), ['approval', 'two_person', 'separation', 'two_key'])
  for (const d of Object.values(DEFINITIONS)) assert.ok(d.plain.length > 30 && d.example)
})

test('buttons carry the servers verdict and reason; actions that do not apply are left out; the UI decides nothing', () => {
  const can = {
    approve: { allowed: false, reason: 'no_grant', text: 'You do not hold the approve permission at this scope.' },
    reject: { allowed: true, reason: 'grant', text: '' },
    comment: { allowed: true, reason: 'submitter', text: '' },
    withdraw: { allowed: false, reason: 'not_open', text: 'x' },
  }
  const b = buttonsFor(can)
  assert.deepEqual(b.map(x => x.id), ['approve', 'reject', 'comment'])
  assert.equal(b[0].allowed, false)
  assert.match(b[0].text, /permission/)
  assert.equal(b[1].allowed, true)
  assert.deepEqual(buttonsFor(null), [])
  assert.equal(buttonsFor({}).length, 0)
  assert.equal(buttonsFor({ approve: { allowed: 'yes' } })[0].allowed, false, 'only a literal true allows')
  assert.ok(ACTIONS.filter(a => a.danger).length >= 3)
})

test('chips count and filter', () => {
  const rows = [{ status: 'pending_review' }, { status: 'in_workflow' }, { status: 'approved' }, { status: 'rejected' }, { status: 'revoked' }]
  assert.deepEqual(chipCounts(rows).map(c => c.count), [5, 2, 1, 2])
  assert.equal(byChip(rows, 'open').length, 2)
  assert.equal(byChip(rows, 'closed').length, 2)
  assert.equal(byChip(rows, 'all').length, 5)
  assert.deepEqual(chipCounts(null).map(c => c.count), [0, 0, 0, 0])
})

test('empty states are honest about a missing backend and never say something went wrong', () => {
  const none = emptyState({ connected: false }, 'all', false)
  assert.equal(none.title, 'No approvals backend connected')
  assert.equal(none.kind, 'no-backend')
  assert.equal(emptyState({ connected: true }, 'pending', false).title, 'Nothing is waiting for you')
  assert.equal(emptyState({ connected: true }, 'all', true).kind, 'filtered')
  for (const v of ['all', 'mine', 'pending']) for (const c of [true, false]) {
    const e = emptyState({ connected: c }, v, false)
    assert.ok(!/something went wrong/i.test(e.title + e.body))
  }
})

test('change errors speak plainly', () => {
  assert.match(changeError(409, { error: 'stale_request' }), /reload/)
  assert.match(changeError(403, { message: 'No.' }), /No\./)
  assert.match(changeError(503, { error: 'audit_unavailable' }), /audit log/)
  assert.match(changeError(409, { error: 'separation_of_duties' }), /submitter/)
  assert.ok(!/something went wrong/i.test(changeError(500, null)))
})

test('the dialog needs a reason, and a delegate needs a person', () => {
  assert.equal(checkDialog('approve', '  ', ''), 'A reason is required.')
  assert.equal(checkDialog('approve', 'ok', ''), '')
  assert.match(checkDialog('delegate', 'on leave', ''), /Name the person/)
  assert.equal(checkDialog('delegate', 'on leave', 'sam'), '')
  assert.match(checkDialog('approve', 'x'.repeat(1001), ''), /too long/)
})

test('two-key model, urls and times', () => {
  assert.equal(twoKeyModel(null), null)
  const m = twoKeyModel({ orgs: ['a', 'b'], held: [{ org: 'a', sub: 'ann' }], missing: ['b'] })
  assert.deepEqual(m.rows, [{ org: 'a', held: true, by: 'ann' }, { org: 'b', held: false, by: '' }])
  assert.deepEqual(m.missing, ['b'])
  assert.equal(listUrl('mine'), '/api/approvals?view=mine')
  assert.equal(listUrl('x&y'), '/api/approvals?view=all')
  assert.equal(fmtTime(0), '')
  assert.equal(fmtTime(86400), '1970-01-02 00:00 UTC')
  assert.equal(eventLine({ at: 86400, actor: 'ann', action: 'approved', reason: 'ok' }).actor, 'ann')
  assert.equal(eventLine(null).actor, 'unknown')
})

test('compliance approvals panel: count and oldest age from the real queue, denied and failed said plainly', () => {
  const now = Date.parse('2026-11-07T12:00:00Z')
  const at = d => (now - d * 864e5) / 1000
  const m = approvalsPanelModel({ data: { backend: { connected: true }, requests: [{ id: 'a', status: 'pending_review', events: [{ action: 'submitted', at: at(5) }] }, { id: 'b', status: 'in_workflow', events: [{ action: 'submitted', at: at(1) }] }] } }, now)
  assert.equal(m.state, 'ok'); assert.equal(m.count, 2); assert.equal(m.oldest, '5 d'); assert.equal(m.stale, true)
  assert.equal(approvalsPanelModel({ data: { backend: { connected: true }, requests: [] } }, now).count, 0)
  assert.equal(approvalsPanelModel({ data: { backend: { connected: false }, requests: [] } }, now).state, 'no-backend')
  assert.equal(approvalsPanelModel({ denied: true, error: 'x' }, now).state, 'denied')
  assert.equal(approvalsPanelModel({ error: 'HTTP 500' }, now).state, 'error')
  assert.equal(approvalsPanelModel({ loading: true }, now).state, 'loading')
  assert.equal(approvalsPanelModel({ data: { requests: [] } }).link.to, '/guard/approvals')
})

test('compliance approvals panel: denied comes as data and is read first', () => {
  assert.equal(approvalsPanelModel({ data: { denied: true } }).state, 'denied')
  assert.equal(approvalsPanelModel({ data: { denied: true }, error: 'x' }).state, 'denied')
})
const res = (status, body) => async () => ({ status, ok: status >= 200 && status < 300, json: async () => body })
test('readPendingApprovals: 403 is data, failures throw, ok returns the body', async () => {
  assert.deepEqual(await readPendingApprovals(res(403, { error: 'forbidden' })), { denied: true })
  const body = { backend: { connected: true }, requests: [] }
  assert.deepEqual(await readPendingApprovals(res(200, body)), body)
  await assert.rejects(readPendingApprovals(res(500, { error: 'boom' })))
  await assert.rejects(readPendingApprovals(async () => { throw new Error('network') }))
  let url = ''
  await readPendingApprovals(async u => { url = u; return { status: 200, ok: true, json: async () => body } })
  assert.equal(url, '/api/approvals?view=pending')
})
test('approvalIdParam: only plain ids are accepted', () => {
  assert.equal(approvalIdParam('apr_7'), 'apr_7')
  assert.equal(approvalIdParam('a.b-c'), 'a.b-c')
  for (const bad of [null, '', '..', '.', '...', 'a/b', 'a b', '<x>', 'x'.repeat(129)]) assert.equal(approvalIdParam(bad), null)
  assert.equal(approvalIdParam('x'.repeat(128)), 'x'.repeat(128))
})
