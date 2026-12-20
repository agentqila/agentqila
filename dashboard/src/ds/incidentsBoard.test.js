import test from 'node:test'
import assert from 'node:assert/strict'
import { DEFINITIONS, STATUS, chipCounts, byChip, fmtTime, fmtUnit, detectorState, emptyText, badgeText, canChange, actionsFor, explainModel, eventWord, severityInfo } from './incidentsBoard.js'

const status = (o = {}) => ({ core: 'available', on: true, has_history: true, watching: ['a', 'b'], history: { a: { history_days: 12.5 } }, tick: {}, needs: '7 days of history per series', ...o })

test('definitions are plain and carry an example', () => {
  for (const d of Object.values(DEFINITIONS)) { assert.ok(d.plain.length > 40 && d.example.length > 20) }
  assert.match(DEFINITIONS.anomaly.plain, /far from its own history/)
  assert.match(DEFINITIONS.incident.plain, /needs a person/)
})

test('chips count each status and filter', () => {
  const rows = [{ status: 'open' }, { status: 'open' }, { status: 'resolved' }]
  assert.deepEqual(chipCounts(rows).map(c => [c.id, c.count]), [['all', 3], ['open', 2], ['acknowledged', 0], ['resolved', 1]])
  assert.equal(byChip(rows, 'open').length, 2)
  assert.equal(byChip(rows, 'all').length, 3)
  assert.deepEqual(chipCounts(null).map(c => c.count), [0, 0, 0, 0])
  assert.equal(STATUS.length, 3)
})

test('time and unit formatting', () => {
  assert.equal(fmtTime(1793889000), '2026-11-05 14:30 UTC')
  assert.equal(fmtTime(null), '')
  assert.equal(fmtUnit('fraction', 0.384), '38.4%')
  assert.equal(fmtUnit('usd', 12.3456), '$12.35')
  assert.equal(fmtUnit('usd', 1234), '$1234')
  assert.equal(fmtUnit('ms', 812.4), '812 ms')
  assert.equal(fmtUnit('fraction', NaN), '')
})

test('detector state: off, unavailable, warming, error, watching; never a bare no data', () => {
  assert.equal(detectorState(null).kind, 'loading')
  assert.equal(detectorState(status({ core: 'unavailable' })).kind, 'unavailable')
  const off = detectorState(status({ on: false }))
  assert.equal(off.kind, 'off'); assert.match(off.detail, /empty by design/)
  const warm = detectorState(status({ has_history: false }))
  assert.equal(warm.kind, 'warming'); assert.match(warm.headline, /Warming up/); assert.match(warm.headline, /12\.5 days/)
  assert.equal(detectorState(status({ tick: { last_error: 'ValueError' } })).kind, 'error')
  const ok = detectorState(status(), 0)
  assert.equal(ok.kind, 'watching'); assert.match(ok.headline, /watching 2 series, nothing unusual/)
  assert.match(detectorState(status(), 3).headline, /3 open/)
  assert.match(ok.detail, /5 series have too little history/)
})

test('empty text follows the state', () => {
  assert.match(emptyText({ kind: 'off' }), /detector is off/)
  assert.match(emptyText({ kind: 'warming' }), /collecting history/)
  assert.match(emptyText({ kind: 'watching' }), /inside its usual range/)
  assert.match(emptyText({ kind: 'watching' }, true), /filter/)
})

test('the badge shows only when the server says detector on with history, and something is unresolved', () => {
  assert.equal(badgeText(null), null)
  assert.equal(badgeText({ show_badge: false, unresolved: 5 }), null)
  assert.equal(badgeText({ show_badge: true, unresolved: 0 }), null)
  assert.equal(badgeText({ show_badge: true, unresolved: 3 }), '3')
  assert.equal(badgeText({ show_badge: true, unresolved: 250 }), '99+')
  assert.equal(badgeText({ unresolved: 3 }), null)
})

test('permission awareness: the core list decides when loaded', () => {
  assert.equal(canChange('viewer', ['read', 'write']), true)
  assert.equal(canChange('admin', ['read']), false)
  assert.equal(canChange('operator', null), true)
  assert.equal(canChange('viewer', null), false)
})

test('buttons follow the lifecycle', () => {
  assert.deepEqual(actionsFor({ status: 'open' }), { acknowledge: true, resolve: true, assign: true })
  assert.deepEqual(actionsFor({ status: 'acknowledged' }), { acknowledge: false, resolve: true, assign: true })
  assert.deepEqual(actionsFor({ status: 'resolved' }), { acknowledge: false, resolve: false, assign: false })
  assert.deepEqual(actionsFor(null), { acknowledge: false, resolve: false, assign: false })
})

test('explain model: sentences from the server, numbers in the unit, runs and events', () => {
  const m = explainModel({
    title: 't', summary: { what: 'W', versus: 'V', why: 'Y', todo: ['do a'], unit: 'fraction' },
    what_changed: { observed: 0.4, baseline_median: 0.05, mad: 0.01, robust_z: -9.5, window_start: 1793889000, window_end: 1793892600, unit: 'fraction' },
    runs: [{ run_id: 'r1' }], events: [{ id: 1, at: 1793889000, kind: 'opened', actor: 'system' }],
  })
  assert.equal(m.what, 'W'); assert.deepEqual(m.todo, ['do a'])
  assert.deepEqual(m.rows.map(r => r[1]).slice(0, 4), ['40.0%', '5.0%', '1.0%', '9.5'])
  assert.match(m.rows[4][1], /2026-11-05 14:30 UTC to 2026-11-05 15:30 UTC/)
  assert.equal(m.runs[0].to, '/runs/r1'); assert.equal(m.events[0].when, '2026-11-05 14:30 UTC')
  assert.equal(explainModel(null), null)
  assert.equal(explainModel({}).todo.length, 0)
})

test('event and severity words', () => {
  assert.equal(eventWord('auto_resolved'), 'Resolved itself (back inside its usual range)')
  assert.equal(eventWord('weird'), 'weird')
  assert.equal(severityInfo('critical').tone, 'bad')
  assert.equal(severityInfo('x').label, 'x')
})

// ---- owners and expectations ----------------------------------------------------------------------------------------
import * as ib from './incidentsBoard.js'

test('owner label: a person or group, unassigned when it is gone, the acknowledge name otherwise', () => {
  assert.equal(ib.ownerLabel({ owner_type: 'user', owner_id: 'ana', owner_name: 'Ana', owner_valid: true }), 'Ana')
  assert.equal(ib.ownerLabel({ owner_type: 'group', owner_id: 'g1', owner_name: 'Ops', owner_valid: true }), 'Ops (group)')
  assert.equal(ib.ownerLabel({ owner_type: 'user', owner_id: 'ana', owner_valid: false }), 'unassigned') // a disabled owner is never shown as a name
  assert.equal(ib.ownerLabel({ owner_type: 'unassigned', owner_id: '', owner: 'bob' }), 'bob')
  assert.equal(ib.ownerLabel({ owner_type: 'unassigned', owner_id: '', owner: '' }), 'unassigned')
  assert.equal(ib.ownerLabel(null), 'unassigned')
})

test('owner filter builds the list url and the picker splits users from groups', () => {
  assert.equal(ib.listUrl(''), '/api/incidents')
  assert.equal(ib.listUrl('me'), '/api/incidents?owner=me')
  assert.equal(ib.listUrl('unassigned'), '/api/incidents?owner=unassigned')
  assert.equal(ib.listUrl('everyone'), '/api/incidents')
  const o = ib.ownerOptions([{ id: 'g', kind: 'group', name: 'Ops' }, { id: 'a', kind: 'user', name: 'Ana' }, { id: 'b', kind: 'user', name: '' }])
  assert.deepEqual(o.users.map(x => x.label), ['Ana', 'b'])
  assert.deepEqual(o.groups.map(x => x.value), ['g'])
  assert.deepEqual(ib.ownerOptions(null), { users: [], groups: [] })
})

test('permissions: expecting needs config, assigning needs write', () => {
  assert.equal(ib.canExpect('admin', ['read', 'write', 'config']), true)
  assert.equal(ib.canExpect('operator', ['read', 'write']), false)
  assert.equal(ib.canExpect('operator', undefined), false)
  assert.equal(ib.canExpect('admin', undefined), true)
  assert.equal(ib.canAssign('operator', ['write']), true)
  assert.equal(ib.canAssign('viewer', ['read']), false)
})

test('defaults match the server: 30 days, 180 at most, 1.5 times the largest value seen', () => {
  assert.equal(ib.EXPECT_DEFAULT_DAYS, 30)
  assert.equal(ib.EXPECT_MAX_DAYS, 180)
  assert.equal(ib.EXPECT_DEFAULT_CAP, 1.5)
  assert.ok(ib.EXPECT_DAY_CHOICES.includes(30) && Math.max(...ib.EXPECT_DAY_CHOICES) === 180)
})

test('recurrence in words, including any time and past midnight', () => {
  assert.equal(ib.windowText(null), 'any time')
  assert.equal(ib.windowText({ days: [0, 2], start_hour: 9, end_hour: 17 }), 'Monday and Wednesday, 09:00 to 17:00 UTC')
  assert.equal(ib.windowText({ days: [], start_hour: 0, end_hour: 24 }), 'every day, all day')
  assert.equal(ib.windowText({ days: [6], start_hour: 22, end_hour: 6 }), 'Sunday, 22:00 to 06:00 UTC (past midnight)')
  assert.equal(ib.windowText({ days: [0, 1, 4], start_hour: 1, end_hour: 2 }), 'Monday, Tuesday and Friday, 01:00 to 02:00 UTC')
})

test('the form: a reason is required, days 1 to 180, hours must differ; body and query follow the form', () => {
  const ok = { reason: 'load test', days: 30, cap_factor: 1.5, recurring: false, weekdays: [] }
  assert.deepEqual(ib.expectProblems(ok), [])
  assert.equal(ib.expectProblems({ ...ok, reason: '  ' }).length, 1)
  assert.equal(ib.expectProblems({ ...ok, days: 181 }).length, 1)
  assert.equal(ib.expectProblems({ ...ok, days: 0 }).length, 1)
  assert.equal(ib.expectProblems({ ...ok, days: 2.5 }).length, 1)
  assert.equal(ib.expectProblems({ ...ok, recurring: true, start_hour: 5, end_hour: 5, days: 30 }).length, 1)
  assert.equal(ib.windowOf(ok), null)
  const rec = { ...ok, recurring: true, weekdays: [2, 0], start_hour: 9, end_hour: 17 }
  assert.deepEqual(ib.windowOf(rec), { days: [0, 2], start_hour: 9, end_hour: 17 })
  assert.equal(ib.previewQuery(ok), 'days=30&cap_factor=1.5')
  assert.equal(ib.previewQuery({ ...rec, days: 60 }), 'days=60&cap_factor=1.5&window_days=0%2C2&start_hour=9&end_hour=17')
  assert.deepEqual(ib.expectBody(ok), { reason: 'load test', days: 30, cap_factor: 1.5, window: null })
  assert.equal(ib.expectBody(ok, true).confirm_text, 'EXPECTED')
})

test('the preview says what it would have suppressed, or that it cannot tell and a typed confirmation is needed', () => {
  assert.equal(ib.previewModel(null).kind, 'loading')
  const m = ib.previewModel({ computable: true, days: 30, incidents: 5, incidents_suppressed: 4, detections: 12, detections_suppressed: 9, detections_exceeding: 2 })
  assert.match(m.text, /Would have suppressed 4 of the last 30 days' 5 incidents \(9 of 12 detections\)\./)
  assert.match(m.text, /2 would still have opened an incident/)
  assert.equal(m.needsConfirm, false)
  assert.match(ib.previewModel({ computable: true, days: 30, incidents: 1, incidents_suppressed: 1, detections: 1, detections_suppressed: 1 }).text, /1 of the last 30 days' 1 incident /)
  const u = ib.previewModel({ computable: false, why: 'There is no stored history for this series and scope, so a replay is not possible.' })
  assert.equal(u.needsConfirm, true)
  assert.match(u.text, /no stored history/)
  assert.equal(ib.previewModel({ error: 'x' }).needsConfirm, true)
})

test('expiry reads for review: warn in the last week, lapsed is bad, revoked is plain', () => {
  assert.deepEqual(ib.expiryInfo({ status: 'in_force', days_left: 30, needs_review: false }), { text: 'expires in 30 days', tone: 'ok' })
  assert.deepEqual(ib.expiryInfo({ status: 'in_force', days_left: 3, needs_review: true }), { text: 'expires in 3 days', tone: 'warn' })
  assert.equal(ib.expiryInfo({ status: 'in_force', days_left: 1, needs_review: true }).text, 'expires within a day')
  assert.equal(ib.expiryInfo({ status: 'lapsed' }).tone, 'bad')
  assert.equal(ib.expiryInfo({ status: 'revoked' }).text, 'revoked')
  assert.equal(ib.reviewCount([{ needs_review: true }, { needs_review: false }, { needs_review: true }]), 2)
  assert.equal(ib.reviewCount(null), 0)
})

test('what an expectation suppressed, in words', () => {
  assert.equal(ib.suppressedText({ matched: 0 }), 'has not matched anything yet')
  assert.match(ib.suppressedText({ matched: 12, suppressed_incidents: 3, last_matched_at: 1793889000 }), /^12 detections in 3 incidents; last matched 2026-11-05 14:30 UTC$/)
  assert.match(ib.suppressedText({ matched: 1, suppressed_incidents: 1, last_matched_at: 1793889000 }), /^1 detection in 1 incident;/)
})

test('detections are marked when suppressed or beyond an expectation', () => {
  assert.deepEqual(ib.detectionState({ suppressed_by: 4, incident_id: null }), { text: 'Suppressed by expectation #4', tone: 'info' })
  assert.deepEqual(ib.detectionState({ exceeds_by: 4, incident_id: 9 }), { text: 'Exceeds expectation #4', tone: 'warn' })
  assert.equal(ib.detectionState({ incident_id: 9 }).text, 'In an incident')
  assert.equal(ib.detectionState({}).text, '')
})

test('band text and the new event words', () => {
  assert.equal(ib.bandText({ side: 'above', limit: 0.6 }, 'fraction'), 'up to 60.0%')
  assert.equal(ib.bandText({ side: 'below', limit: 2 }, 'usd'), 'down to $2.00')
  assert.equal(ib.bandText(null, 'usd'), '')
  for (const k of ['assigned', 'marked_expected', 'exceeds_expectation', 'escalation']) assert.notEqual(ib.eventWord(k), k)
})

test('a failed detector-status read is "could not read", never "off"', async () => {
  const { readDetectorStatus, detectorUnreadable, DETECTOR_UNREADABLE, DETECTOR_SETTINGS_PATH } = await import('./incidentsBoard.js')
  const { anomalyHeadline } = await import('./anomaliesLive.js')
  const failed = await readDetectorStatus(async () => { throw new Error('HTTP 500') })
  assert.deepEqual(failed, { read_error: 'HTTP 500' })
  assert.equal(detectorUnreadable(failed), true); assert.equal(detectorUnreadable({ on: false }), false); assert.equal(detectorUnreadable(null), false)
  assert.deepEqual(await readDetectorStatus(async () => ({ on: true })), { on: true })
  const s = detectorState(failed)
  assert.equal(s.kind, 'unreadable'); assert.equal(s.headline, DETECTOR_UNREADABLE); assert.match(s.detail, /HTTP 500/)
  assert.notEqual(detectorState({ on: false }).kind, 'unreadable')
  assert.equal(anomalyHeadline(failed, []), 'Could not read the detector state')
  assert.equal(DETECTOR_SETTINGS_PATH, '/incidents')
})
