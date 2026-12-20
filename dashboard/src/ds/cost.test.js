import test from 'node:test'
import assert from 'node:assert/strict'
import { badgeTone } from './badges.js'
import {
  COST_WINDOWS, boundLine, budgetBadge, costRows, costTotals, dailySeries, enforceLine, exhausted, failLine, money,
  reasonText, reconciliationBadge, resetsText, toMicros, toUsd, usedPct, windowLabel,
} from './cost.js'

test('money: dollars with 2 decimals, 4 below $1, from usd or micro-dollars', () => {
  assert.equal(money(1550), '$1,550.00')
  assert.equal(money('500.00'), '$500.00')
  assert.equal(money(812.4), '$812.40')
  assert.equal(money(0.042), '$0.0420')
  assert.equal(money(0.99999), '$1.00', 'rounds to a dollar: 2 decimals')
  assert.equal(money(0), '$0.00')
  assert.equal(money(0.00001), '< $0.0001')
  assert.equal(money(-3.5), '-$3.50')
  assert.equal(money(50_030_000, 'micros'), '$50.03')
  assert.equal(money({ micros: 42_000 }), '$0.0420')
  assert.equal(money({ usd: '1000' }), '$1,000.00')
  assert.equal(money(1_234_567_890n), '$1,234.57', 'a bigint is micro-dollars')
  for (const bad of [null, undefined, '', 'abc', NaN, Infinity, {}]) assert.equal(money(bad), '—', String(bad))
  assert.equal(toUsd(2_000_000, 'micros'), 2)
  assert.equal(toUsd('x'), null)
  assert.equal(money(-0.00001), '> -$0.0001')
  assert.equal(money(-0), '$0.00')
  assert.equal(money(-0.5), '-$0.5000')
  assert.equal(money(0.004999), '$0.0050')
  assert.equal(money(1.005), '$1.01')
  assert.equal(money(1e15), '$1,000,000,000,000,000.00')
  assert.equal(money(12_345_678_901_234_567_891n), '$12,345,678,901,234.57', 'bigint past 2^53 keeps its cents')
  assert.equal(money(10n ** 400n), '—')
  assert.equal(money(-Infinity), '—')
  assert.equal(money('1e400'), '—')
  assert.equal(money(Number.MAX_VALUE, 'micros'), money(Number.MAX_VALUE / 1e6))
  const cyc = {}
  cyc.micros = cyc
  assert.equal(money(cyc), '—')
  assert.equal(money({ usd: null }), '—')
  for (const odd of [Symbol('x'), () => 1, [], true]) assert.doesNotThrow(() => money(odd))
})

test('budgetBadge maps every reason to a status with a tone, and clamps the bar', () => {
  const s = (reason, extra = {}) => ({ action: 'allow', reason, pct: 40, ...extra })
  assert.deepEqual(budgetBadge(null), { status: 'none', label: 'no budget', pct: null })
  assert.deepEqual(budgetBadge(s('no_budget')), { status: 'none', label: 'no budget', pct: null })
  assert.deepEqual(budgetBadge(s('within')), { status: 'ok', label: 'ok', pct: 40 })
  assert.equal(budgetBadge(s('budget_warning', { action: 'warn', pct: 85 })).status, 'warning')
  assert.equal(budgetBadge(s('budget_exceeded', { action: 'warn', pct: 130 })).status, 'exceeded')
  assert.deepEqual(budgetBadge(s('budget_exhausted', { action: 'block', pct: 100.06 })),
    { status: 'blocked', label: 'blocked', pct: 100 })
  assert.equal(budgetBadge(s('budget_unknown')).status, 'unknown')
  assert.equal(budgetBadge(s('budget_unavailable', { action: 'unavailable' })).status, 'unknown')
  assert.equal(budgetBadge(s('weird', { action: 'block' })).status, 'blocked', 'block action wins')
  assert.equal(budgetBadge(s('weird')).status, 'unknown', 'an unknown reason never reads as ok')
  for (const st of ['ok', 'warning', 'exceeded', 'blocked', 'unknown', 'none']) assert.ok(badgeTone(st), st)
  assert.equal(badgeTone('warning'), 'warning')
  assert.equal(badgeTone('blocked'), 'danger')
  // pct from the micro-dollar numbers when the status has none.
  assert.equal(usedPct({ spent_micros: 25_000_000, limit_micros: 100_000_000 }), 25)
  assert.equal(usedPct({ pct: -5 }), 0)
  assert.equal(usedPct({ spent_micros: 1 }), null)
  assert.equal(usedPct(null), null)
})

test('reasonText, enforceLine and boundLine say the consequence in one line', () => {
  for (const code of ['no_budget', 'within', 'budget_warning', 'budget_exceeded', 'budget_exhausted', 'budget_unknown',
    'budget_unavailable', 'workspace_archived']) {
    assert.ok(reasonText(code).endsWith('.') && reasonText(code) !== code, code)
  }
  assert.match(reasonText('budget_unknown'), /fail open/)
  assert.match(reasonText('budget_unavailable'), /fail closed/)
  assert.equal(reasonText('something_new'), 'something_new')
  assert.equal(reasonText(null), '—')
  assert.equal(reasonText('toString'), 'toString')

  assert.match(enforceLine('warn', 80), /^Warns at 80% .*never refused\.$/)
  assert.match(enforceLine('block', 90), /^Warns at 90% .*refused \(400 budget_exhausted\)/)
  assert.match(enforceLine('block', 100), /^No warning before the limit;/)
  assert.match(enforceLine('warn'), /80%/)
  assert.match(enforceLine('warn', 0), /80%/, 'an out-of-range percentage reads as the default')
  assert.match(boundLine(), /in flight plus the other proxy replicas' traffic since their last flush/)
  assert.match(boundLine(), /about 2 s of it on a fast database, and more for a replica whose flushes keep failing\.$/)
  assert.doesNotMatch(boundLine(), /at most/)
})

test('windowLabel names the UTC month for the period, and resetsText the reset day', () => {
  assert.deepEqual(COST_WINDOWS, ['period', '7d', '30d', '90d'])
  const now = Date.parse('2026-10-19T12:00:00Z')
  assert.equal(windowLabel('period', now), 'This month (Oct 2026)')
  assert.equal(windowLabel('period', now / 1000), 'This month (Oct 2026)', 'epoch seconds')
  assert.equal(windowLabel('period', '2026-12-31T23:59:59Z'), 'This month (Dec 2026)')
  assert.equal(windowLabel('period', new Date('2027-01-01T00:00:00Z')), 'This month (Jan 2027)', 'UTC, not local')
  assert.equal(windowLabel('bogus', now), 'This month (Oct 2026)')
  assert.equal(windowLabel('7d', now), 'Last 7 days')
  assert.equal(windowLabel('30d', now), 'Last 30 days')
  assert.equal(windowLabel('90d', now), 'Last 90 days')
  assert.equal(windowLabel('period', 'garbage'), 'This month')
  assert.equal(resetsText(Date.parse('2026-11-01T00:00:00Z') / 1000), 'resets 1 Nov')
  assert.equal(resetsText(null), '')
  assert.equal(resetsText(1e20), '')
  assert.equal(windowLabel('period', Date.parse('2026-10-31T23:59:59.999Z')), 'This month (Oct 2026)')
  assert.equal(windowLabel('period', Date.parse('2026-11-01T00:00:00Z')), 'This month (Nov 2026)')
})

const API = {
  window: 'period',
  workspaces: [
    { workspace_id: 'ws_res', name: 'Research', spend_usd: '360.27', requests: 900, cache_savings_usd: 1320,
      compression_savings_usd: 27.12, forecast_usd: 577, unpriced_requests: 2, warned: 0, blocked: 0, budget: null },
    { workspace_id: 'ws_sup', name: 'Support', spend_usd: 50.03, requests: 120, cache_savings_usd: 210,
      compression_savings_usd: 4.11, warned: 1, blocked: 37, forecast_micros: 90_000_000,
      budget: { limit_usd: '50.00', warn_pct: 80, enforce: 'block',
        status: { action: 'block', reason: 'budget_exhausted', pct: 100.06, spent_micros: 50_030_000,
          limit_micros: 50_000_000, forecast_micros: 90_000_000 } } },
    { workspace_id: 'ws_fin', name: 'Finance', spend_usd: 402.1, requests: 1000, cache_savings_usd: 1410,
      compression_savings_usd: 30.02, warned: 0, blocked: 0,
      budget: { limit_usd: 1000, warn_pct: 80, enforce: 'warn',
        status: { action: 'allow', reason: 'within', pct: 40.21, forecast_micros: 644_000_000 } } },
    { workspace_id: 'ws_old', name: 'Old', status: 'archived', spend_usd: 0, requests: 0 },
    null,
  ],
  unattributed: { spend_usd: 0, requests: 3, cache_savings_usd: 0, compression_savings_usd: 0 },
}

test('costRows: one row per workspace by spend, the unattributed row last, numbers from the server', () => {
  const rows = costRows(API)
  assert.deepEqual(rows.map(r => r.name), ['Finance', 'Research', 'Support', 'Old', 'Unattributed'])
  const [fin, res, sup, old, un] = rows
  assert.deepEqual(fin, { id: 'ws_fin', name: 'Finance', archived: false, unattributed: false, spendUsd: 402.1,
    limitUsd: 1000, enforce: 'warn', badge: { status: 'ok', label: 'ok', pct: 40.21 }, forecastUsd: 644,
    cacheUsd: 1410, compressionUsd: 30.02, requests: 1000, unpriced: 0, warned: 0, blocked: 0 })
  assert.equal(res.limitUsd, null)
  assert.deepEqual(res.badge, { status: 'none', label: 'no budget', pct: null })
  assert.equal(res.forecastUsd, 577)
  assert.equal(res.spendUsd, 360.27, 'decimal strings read as dollars')
  assert.equal(res.unpriced, 2)
  assert.equal(sup.badge.status, 'blocked')
  assert.equal(sup.badge.pct, 100)
  assert.equal(sup.limitUsd, 50)
  assert.equal(sup.enforce, 'block')
  assert.equal(sup.forecastUsd, null, 'a blocked workspace has no forecast (shown as —)')
  assert.equal(sup.blocked, 37)
  assert.equal(old.archived, true)
  assert.equal(old.badge.status, 'none')
  assert.equal(un.unattributed, true)
  assert.equal(un.badge, null)
  assert.equal(un.requests, 3)

  const t = costTotals(rows)
  assert.equal(Math.round(t.spendUsd * 100), 81240)
  assert.equal(t.budgetUsd, 1050)
  assert.equal(t.forecastUsd, undefined, 'the org forecast is the server\'s totals.forecast_micros')
  assert.equal(Math.round(t.cacheUsd * 100), 294000)
  assert.equal(Math.round(t.compressionUsd * 100), 6125)
  assert.equal(t.requests, 2023)
})

test('costRows tolerates empty and partial answers', () => {
  assert.deepEqual(costRows(null), [])
  assert.deepEqual(costRows({}), [])
  const [r] = costRows({ workspaces: [{ id: 'ws_x', budget: { limit_micros: 5_000_000 } }] })
  assert.equal(r.name, 'ws_x')
  assert.equal(r.spendUsd, 0)
  assert.equal(r.limitUsd, 5)
  assert.equal(r.badge.status, 'unknown', 'a budget with no status yet is not claimed ok')
  const [nb] = costRows({ workspaces: [{ workspace_id: 'ws_n', budget_status: { action: 'allow', reason: 'no_budget',
    limit_micros: 0, pct: 0, forecast_micros: 7_000_000 } }] })
  assert.equal(nb.limitUsd, null, 'budget_status_of without a budget has limit 0: no budget, not $0.00')
  assert.equal(nb.badge.status, 'none')
  assert.equal(nb.forecastUsd, 7)
  assert.deepEqual(costTotals(null), { spendUsd: 0, budgetUsd: 0, cacheUsd: 0, compressionUsd: 0, requests: 0 })
  const [un] = costRows({ workspaces: [{ workspace_id: 'ws_u', forecast_micros: 3_000_000, budget: { limit_usd: '5.00',
    status: { action: 'block', reason: 'budget_unavailable', limit_micros: 5_000_000, forecast_micros: 3_000_000 } } }] })
  assert.equal(un.forecastUsd, 3, 'refused because counters are stale (fail closed) is not exhausted: forecast kept')
})

test('costTotals sums exactly and costRows prefers the integer micros', () => {
  const rows = costRows({ workspaces: [
    { workspace_id: 'ws_a', spend_usd: 0.1, cache_savings_usd: 0.1 },
    { workspace_id: 'ws_b', spend_usd: 0.2, cache_savings_usd: 0.2 },
    { workspace_id: 'ws_c', spend_usd: 9.99, spend_micros: 1_234_567 },
  ] })
  assert.equal(rows.find(r => r.id === 'ws_c').spendUsd, 1.234567, 'spend_micros wins over a rounded spend_usd')
  const t = costTotals(rows)
  assert.equal(t.cacheUsd, 0.3)
  assert.equal(t.spendUsd, 1.534567)
  assert.equal(money(t.spendUsd), '$1.53')
})

test('toMicros: integer micro-dollars for chart heights', () => {
  assert.equal(toMicros(0.42), 420_000)
  assert.equal(toMicros('1.000001'), 1_000_001)
  assert.equal(toMicros(5_000_000, 'micros'), 5_000_000)
  assert.equal(toMicros(null), 0)
  assert.equal(toMicros('x'), 0)
})

test('dailySeries: one stacked key per workspace that spent, days ascending, gaps as 0', () => {
  const s = dailySeries({
    workspaces: [
      { workspace_id: 'ws_fin', name: 'Finance', daily: [{ day: '2026-10-02', spend_usd: 1.5 }, { day: '2026-10-01', spend_usd: 0.25 }] },
      { workspace_id: 'ws_sup', name: 'Support', daily: [{ day: '2026-10-02', spend_usd: '2.000001' }] },
      { workspace_id: 'ws_idle', name: 'Idle', daily: [{ day: '2026-10-01', spend_usd: 0 }] },
      { workspace_id: 'ws_none', name: 'None' },
    ],
    unattributed: { daily: [{ day: '2026-10-03', spend_usd: 0.1 }] },
  })
  assert.deepEqual(s.keys, [{ id: 'ws_fin', name: 'Finance' }, { id: 'ws_sup', name: 'Support' },
    { id: 'unattributed', name: 'Unattributed' }])
  assert.deepEqual(s.rows, [
    { day: '2026-10-01', ws_fin: 250_000, ws_sup: 0, unattributed: 0 },
    { day: '2026-10-02', ws_fin: 1_500_000, ws_sup: 2_000_001, unattributed: 0 },
    { day: '2026-10-03', ws_fin: 0, ws_sup: 0, unattributed: 100_000 },
  ])
  assert.deepEqual(dailySeries(null), { keys: [], rows: [] })
  assert.deepEqual(dailySeries({ workspaces: [null, { workspace_id: 'ws_x', daily: [{ spend_usd: 3 }] }] }),
    { keys: [], rows: [] }, 'a day without a date is skipped')
})

test('failLine: the consequence of each fail mode, sticky exhaustion in both', () => {
  assert.match(failLine('open'), /forwarded and recorded \(fail open\)/)
  assert.match(failLine('closed'), /503 \(fail closed\)/)
  for (const m of ['open', 'closed', undefined]) assert.match(failLine(m), /refused in either mode/)
  assert.equal(failLine('bogus'), failLine('open'))
})

test('reconciliationBadge: a warning above a 1% difference or a ledger-only spend', () => {
  assert.equal(reconciliationBadge(null), null)
  assert.deepEqual(reconciliationBadge({ diff_pct: 0.5 }), { status: 'ok', label: 'matches' })
  assert.deepEqual(reconciliationBadge({ diff_pct: -1 }), { status: 'ok', label: 'matches' })
  assert.deepEqual(reconciliationBadge({ diff_pct: 2.345 }), { status: 'warning', label: '+2.3%' })
  assert.deepEqual(reconciliationBadge({ diff_pct: -5 }), { status: 'warning', label: '-5.0%' })
  assert.deepEqual(reconciliationBadge({ diff_pct: null, ledger_micros: 0 }), { status: 'ok', label: 'matches' })
  assert.deepEqual(reconciliationBadge({ diff_pct: null, ledger_micros: 30 }), { status: 'warning', label: 'ledger only' })
})

test('exhausted: only budget.rs\' budget_exhausted refusal', () => {
  assert.equal(exhausted({ action: 'block', reason: 'budget_exhausted' }), true)
  assert.equal(exhausted({ action: 'block', reason: 'budget_unavailable' }), false)
  assert.equal(exhausted({ action: 'warn', reason: 'budget_exceeded' }), false)
  assert.equal(exhausted(null), false)
  assert.equal(exhausted('block'), false)
})
