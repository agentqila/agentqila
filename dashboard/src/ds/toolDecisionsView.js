// The Tool decisions page: what happened to the tools the agents asked to use (approved, refused, failed), from
// GET /api/tool-decisions/summary. Formatting only; the counts and rates come from the server.

import { firstDataNote } from './honestLabels.js'

export const RANGES = [{ id: '24h', days: 1, label: 'Last 24 hours' }, { id: '7d', days: 7, label: 'Last 7 days' }, { id: '30d', days: 30, label: 'Last 30 days' }]
export const OUTCOME_WORDS = {
  approved: 'Approved', rejected_user: 'Refused by the user', denied_rule: 'Denied by a rule', denied_hook: 'Denied by a hook',
  failed: 'Ran and failed', interrupted: 'Interrupted', unknown: 'Unknown',
}
const REFUSED = new Set(['rejected_user', 'denied_rule', 'denied_hook'])

/** The `since` parameter for a range id (ISO), 7 days for an unknown id. */
export function sinceFor(rangeId, now = Date.now()) {
  const r = RANGES.find(x => x.id === rangeId) || RANGES[1]
  return new Date(now - r.days * 864e5).toISOString()
}

const pct = n => (typeof n === 'number' ? `${(n * 100).toFixed(1)}%` : null)
const ms = n => (typeof n === 'number' ? (n >= 1000 ? `${(n / 1000).toFixed(1)} s` : `${Math.round(n)} ms`) : null)

/** The page's figures from a summary; null when the answer is not a summary. Nothing is invented: a missing figure is null. */
export function decisionsModel(d) {
  if (!d || typeof d !== 'object' || typeof d.total !== 'number') return null
  const total = d.total
  const outcomes = Object.entries(d.by_outcome || {}).map(([outcome, n]) => ({
    outcome, word: OUTCOME_WORDS[outcome] || outcome, n, refused: REFUSED.has(outcome), share: total ? n / total : null,
  })).sort((a, b) => b.n - a.n)
  const tools = (Array.isArray(d.by_tool) ? d.by_tool : []).map(t => ({
    key: `${t.tool}|${t.outcome}`, tool: String(t.tool), outcome: t.outcome, word: OUTCOME_WORDS[t.outcome] || t.outcome, n: t.n, refused: REFUSED.has(t.outcome),
  }))
  const gap = d.gap_ms || {}
  return {
    total, outcomes, tools, rate: pct(d.rejection_rate), failed: d.failed || 0,
    gap: { p50: ms(gap.p50), p95: ms(gap.p95), requests: gap.requests || 0, label: gap.label || '' },
    note: d.note || '', empty: total === 0,
    dataSince: firstDataNote(d.first_at),
    toolsCut: d.by_tool_truncated ? `showing top ${d.by_tool_cap || tools.length}` : '',
  }
}
