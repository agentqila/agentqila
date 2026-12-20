import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { guideModel } from './guide.js'
import { partition, actionKind, denyText, applyAction, SNOOZE_MS } from './attention.js'
import { dataHandledModel, dataHandledRows, tokenizationLine } from './dataHandled.js'
import { needDaysNote, trendReadout, trendPill, daysSoFar } from './trend.js'

test('guide: a privilege names itself; a destructive action asks first', () => {
  const a = { label: 'Revoke tokens', to: '/x' }
  const d = guideModel({ action: a, perm: 'manage' })
  assert.equal(d.kind, 'denied'); assert.equal(d.reason, 'Needs manage privilege')
  assert.equal(guideModel({ action: a, confirm: true }).kind, 'confirm')
  assert.equal(guideModel({ action: a, confirm: true, healthy: true }).kind, 'none')
})

test('attention: tabs partition by state; an expired snooze is open again; snooze is 7 days', () => {
  const items = [{ id: 'a', severity: 'low' }, { id: 'b', severity: 'high' }, { id: 'c', severity: 'medium' }, { id: 'd', severity: 'high' }]
  let st = applyAction({}, 'b', 'done', 0)
  st = applyAction(st, 'c', 'snoozed', 1000)
  st = applyAction(st, 'a', 'dismissed')
  const p = partition(items, st, 2000)
  assert.deepEqual(p.open.map(i => i.id), ['d']); assert.deepEqual(p.done.map(i => i.id), ['b'])
  assert.deepEqual(p.snoozed.map(i => i.id), ['c']); assert.deepEqual(p.dismissed.map(i => i.id), ['a'])
  assert.deepEqual(partition(items, st, 1000 + SNOOZE_MS).open.map(i => i.id), ['d', 'c'])
  assert.equal(SNOOZE_MS, 7 * 24 * 3600e3)
  assert.deepEqual(partition(items, applyAction(st, 'b', 'reopen'), 2000).open.map(i => i.id), ['b', 'd'])
})

test('attention: action kinds and the privilege wording', () => {
  const act = { label: 'Pause', to: '/x' }
  assert.equal(actionKind({ action: act }), 'link')
  assert.equal(actionKind({ action: act, confirm: true }), 'confirm')
  assert.equal(actionKind({ action: act, perm: 'manage' }), 'denied')
  assert.equal(actionKind({ action: act, allowed: false }), 'denied')
  assert.equal(actionKind({}), 'none')
  assert.equal(denyText({ perm: 'manage' }), 'Needs manage privilege')
  assert.equal(denyText({ allowed: false, denyReason: 'Ask an org admin' }), 'Ask an org admin')
})

test('data handled: rows for all five tags; untracked classes and tokenized-per-class are never guessed', () => {
  const none = dataHandledRows(dataHandledModel(null))
  assert.deepEqual(none.map(r => r.tag), ['public', 'internal', 'personal-data', 'secret', 'regulated'])
  assert.ok(none.every(r => !r.tracked && r.seen === null && r.parts.every(p => p.count === null)))
  const d = { days: 7, personal_data: { requests: 6, detections: 9, passed: 2, redacted: 3, blocked: 1 }, secret: { requests: 5, detections: 5, blocked: 3 },
    stored: { tokenized: 10, redacted: 1 }, restored: 7, vault_key: true, vault_tokens: 4 }
  const rows = dataHandledRows(dataHandledModel(d))
  const personal = rows.find(r => r.id === 'personal'); const secret = rows.find(r => r.id === 'secret')
  assert.deepEqual(personal.parts.map(p => p.count), [2, 3, null, 1])
  assert.deepEqual(secret.parts.map(p => p.count), [null, null, null, 3]); assert.equal(secret.unseen, 2)
  assert.deepEqual(tokenizationLine(dataHandledModel(d).tokenization), { tokenized: 10, restored: 7, vault: 'on', notRestored: 3 })
  assert.equal(tokenizationLine(null), null)
})

test('trend: needs-days note, sentence and pill', () => {
  assert.equal(needDaysNote(72).text, 'Needs 7 days of data for a trend. 3 days so far.'); assert.equal(needDaysNote(72).pct, 43)
  assert.equal(needDaysNote(24).text, 'Needs 7 days of data for a trend. 1 day so far.')
  assert.equal(daysSoFar(undefined), 0)
  assert.equal(trendReadout([1, 2], {}), null)
  assert.equal(trendReadout([1, 1, 2, 2], { fmt: v => v.toFixed(1), higherIsBetter: false, rangeLabel: '7 days' }),
    'Now 2.0. Average over 7 days: 2.0 against 1.0 in the period before (worsening).')
  assert.deepEqual(trendPill([1, 1, 2, 2], { higherIsBetter: false }), { dir: 'worsening', text: 'Worsening, 100.0% higher' })
  assert.equal(trendPill([10, 10, 10, 10]).text, 'Flat, within 2%')
  assert.equal(trendPill([1]).text, 'Needs data')
})

import { forecastMonth, forecastTile, bannerSegments, grantsByLevel, budgetPanel, auditHighlights, monthClock } from './homeParts.js'
import { runLatencyPoints, percentile } from './runLatency.js'
import { guardRunGuide } from './runGuides.js'
import { NAV, NAV_LEGACY } from '../shell.js'

const D = (day) => new Date(Date.UTC(2026, 10, day))   // November 2026 has 30 days

test('forecast: straight line from the month so far; none before day 2; budget optional', () => {
  assert.deepEqual(monthClock(D(21)), { day: 21, days: 30 })
  assert.equal(forecastMonth(100, 500, D(1)), null)
  const f = forecastMonth(7420, 8000, D(21))
  assert.equal(Math.round(f.forecast), 10600); assert.equal(f.pct, 133); assert.equal(f.overBy.pct, 33); assert.ok(f.daysToLimit >= 1)
  assert.equal(forecastMonth(100, null, D(10)).budget, null)
  assert.equal(forecastTile(100, null, D(10)).noData, 'mini.forecast')
  assert.equal(forecastTile(7420, 8000, D(21)).state, 'Over by 33%')
  assert.equal(forecastTile(100, 8000, D(21)).state, 'On track')
  assert.equal(forecastTile(null, 8000, D(21)).noData, 'mini.forecast')
})

test('banner, grants by level, budget panel, audit highlights', () => {
  const seg = bannerSegments({ spent: 7420, budget: 8000, forecast: forecastMonth(7420, 8000, D(21)) }).map(s => s.text).join('')
  assert.match(seg, /\$7,420 of \$8,000 this month\. Forecast \$10,600, over budget in about \d+ days\./)
  assert.match(bannerSegments({ spent: 5 }).map(s => s.text).join(''), /no budget set/)
  assert.match(bannerSegments({}).map(s => s.text).join(''), /no data/)
  assert.equal(grantsByLevel(null), null)
  const g = grantsByLevel([{ privilege: 'manage', principal_kind: 'user' }, { privilege: 'manage', principal_kind: 'user' }, { privilege: 'read', principal_kind: 'group' }])
  assert.deepEqual(g.map(x => [x.level, x.count]), [['manage', 2], ['content', 0], ['read', 1], ['browse', 0]])
  assert.equal(g[0].who, '2 users'); assert.equal(g[1].who, 'nobody')
  const rows = budgetPanel({ spent: 7420, budget: 8000, forecast: forecastMonth(7420, 8000, D(21)), childBudgetSum: 9000, now: D(21) })
  assert.deepEqual(rows.map(r => r.label), ['Spent so far', 'Forecast at month end', 'Child budgets added up'])
  assert.equal(rows[2].note, 'Higher than this budget by $1,000. Worth a look.')
  assert.equal(budgetPanel({ spent: 5, budget: null, forecast: null, now: D(21) })[1].value, 'no data')
  const hl = auditHighlights([{ id: 1, action: 'GET /x' }, { id: 2, action: 'PUT /api/budgets/x', actor: 'dana' }], () => 'budget', r => r.action.startsWith('PUT'))
  assert.deepEqual(hl.map(h => [h.id, h.kind]), [[2, 'Budget']])
})

test('run latency: buckets of P50/P95/P99; unrecorded and trace-timed rows are skipped', () => {
  assert.equal(percentile([], 0.5), null); assert.equal(percentile([10, 20, 30], 0.5), 20)
  const t = ms => new Date(Date.UTC(2026, 10, 1, 0, 0, 0) + ms).toISOString()
  const rows = [
    { created_at: t(0), latency_ms: 100 }, { created_at: t(1000), latency_ms: 300 }, { created_at: t(2000), latency_ms: null },
    { created_at: t(3000), latency_ms: 500, latency_source: 'trace' }, { created_at: t(4000), latency_ms: 200 },
  ]
  const r = runLatencyPoints(rows, 2)
  assert.equal(r.total, 3); assert.equal(r.points.length, 2)
  assert.equal(r.points.reduce((a, p) => a + p.n, 0), 3)
  assert.deepEqual(runLatencyPoints([], 4), { points: [], spanHours: 0, total: 0 })
  assert.deepEqual(runLatencyPoints([{ created_at: t(0), latency_ms: null }]).points, [])
})

test('run guard guide: healthy without warnings; otherwise names the count', () => {
  assert.equal(guardRunGuide({ warnings: 0, blocks: 0 }, 'r1').healthy, true)
  const g = guardRunGuide({ warnings: 177, blocks: 0 }, 'r1')
  assert.equal(g.healthy, false); assert.equal(g.action.label, 'Review the 177 warnings'); assert.equal(g.action.to, '/runs/r1?tab=warnings')
  assert.equal(guardRunGuide({ warnings: 0, blocks: 0, stopped: true }, 'r1').healthy, false)
})

test('sidebar: Governance and Tools are separate groups; Runs carries the held badge; new pages are listed', () => {
  // the sidebar before step 9 (the rollback target) keeps its groups; the consolidated one is one flat list whose Runs entry carries the badge
  const sections = NAV_LEGACY.dashboard.map(s => s.section)
  assert.deepEqual(sections, ['Monitoring', 'Governance', 'Tools'])
  const all = NAV_LEGACY.dashboard.flatMap(s => s.items)
  assert.ok(all.find(i => i.to === '/runs').debugHeld)
  assert.ok(NAV.dashboard.flatMap(s => s.items).find(i => i.to === '/runs').debugHeld)
  for (const to of ['/runs/heatmap', '/lineage', '/settings/configuration', '/settings/telemetry']) assert.ok(all.some(i => i.to === to), to)
})
