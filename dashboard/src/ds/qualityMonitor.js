// Quality monitor (Guard > Quality monitor), from GET /api/quality-monitor only. The server (Rust statistics) computes
// every rate, interval, p-value and verdict; this file only labels and formats them. Counts and rates: no content.

import { fmtTime } from './format.js'

export const STATE_INFO = {
  off: { label: 'Off', tone: 'text-gray-400', hint: 'The feature is not enabled (CC_STALE_TRUNCATE is off). Nothing is changed and nothing is compared.' },
  shadow: { label: 'Shadow', tone: 'text-cyan-300', hint: 'It records what it would cut and changes nothing. The numbers below are the baseline to judge it by before it is turned on.' },
  on: { label: 'On', tone: 'text-emerald-300', hint: 'It cuts old tool results. A small slice of conversations (the canary) is treated the original way so the two can be compared.' },
  tripped: { label: 'Tripped (off)', tone: 'text-red-300', hint: 'The monitor switched it off because the agents did more rework or hit more errors than the canary. It stays off until an admin re-enables it after reviewing the numbers.' },
}

export const METRIC_LABEL = {
  rework: 'Rework (repeated or re-read calls)',
  refetch: 'Re-fetch after a cut',
  tool_error: 'Tool errors',
  retry: 'Request retries',
}

export const VERDICT_TEXT = {
  not_enough_data: 'Not enough data yet: no verdict until both arms have the minimum number of calls.',
  ok: 'No arm is worse than the other beyond the threshold.',
  worse: 'The feature arm is worse than the control beyond the threshold, with statistical support.',
}

export const pct = (r) => (Number.isFinite(Number(r)) ? `${(Number(r) * 100).toFixed(1)}%` : '-')
export const pts = (d) => (Number.isFinite(Number(d)) ? `${Number(d) >= 0 ? '+' : ''}${Number(d).toFixed(1)} pts` : '-')
export const interval = (ci) => (Array.isArray(ci) && ci.length === 2 ? `${pct(ci[0])} to ${pct(ci[1])}` : '-')

export function fmtWhen(sec) {
  const n = Number(sec)
  if (!Number.isFinite(n) || n <= 0) return 'never'
  return fmtTime(n * 1000, { year: true })   // the viewer's time zone, named (ds/format.js)
}

export function metricRow(m, minCalls) {
  const enough = !!m.enough
  return {
    name: m.name,
    label: METRIC_LABEL[m.name] || m.name,
    main: pct(m.cmp && m.cmp.rate_a), mainCi: interval(m.main_ci), nMain: m.n_main || 0,
    base: pct(m.cmp && m.cmp.rate_b), baseCi: interval(m.base_ci), nBase: m.n_base || 0,
    delta: enough ? pts(m.cmp && m.cmp.delta_pts) : 'not enough data',
    deltaCi: enough && m.cmp ? `${pts(m.cmp.ci_lo_pts)} to ${pts(m.cmp.ci_hi_pts)}` : '',
    worse: !!m.worse, enough, gates: !!m.gates,
    need: enough ? '' : `needs ${minCalls} on each side`,
  }
}

/** The view model of one feature, or null without data. */
export function featureModel(f) {
  if (!f || typeof f !== 'object') return null
  const info = STATE_INFO[f.state] || STATE_INFO.off
  const cmp = f.comparison || {}
  const rows = (cmp.metrics || []).map((m) => metricRow(m, f.min_calls))
  const trip = f.trip
  return {
    feature: f.feature,
    title: f.feature === 'stale_truncate' ? 'Stale-result truncation' : String(f.feature),
    state: f.state, stateLabel: info.label, tone: info.tone, hint: info.hint,
    canary: f.state === 'off' ? 'n/a' : `${Number(f.canary_pct)}% of conversations`,
    rows, verdict: VERDICT_TEXT[cmp.verdict] || '', verdictCode: cmp.verdict || '',
    mainCalls: (f.arms && f.arms.MAIN && f.arms.MAIN.calls) || 0,
    canaryCalls: (f.arms && f.arms.CANARY && f.arms.CANARY.calls) || 0,
    shadowCalls: (f.arms && f.arms.SHADOW && f.arms.SHADOW.calls) || 0,
    minCalls: f.min_calls, maxDelta: f.max_delta_pts,
    lastEvaluated: fmtWhen(f.last_evaluated_at),
    trip: trip ? { reason: trip.reason, at: fmtWhen(trip.at) } : null,
    reset: f.reset ? { at: fmtWhen(f.reset.at), by: f.reset.by } : null,
    canReenable: f.state === 'tripped',
    history: (f.history || []).slice(-14).reverse().map(historyRow),
  }
}

export function historyRow(h) {
  const real = h.real || {}
  return {
    date: h.date || fmtWhen(h.ts).slice(0, 10),
    status: h.status || '-',
    gate: h.offline_gate || '-',
    real: real.ran ? (real.verdict || (real.exit != null ? `failed (${real.exit})` : '-')) : 'not run',
    spend: real.spend_usd != null ? `$${Number(real.spend_usd).toFixed(2)}` : '-',
    bad: h.status === 'loss' || h.status === 'failed',
  }
}
