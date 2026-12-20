// The "Cost and savings" lens of one run: the same figures as the run Overview and the Runs list, read from the one GET /api/runs/{id}
// answer (run totals, cost_split, turns, cache_health). No number is computed here that the Overview does not show; the formatters are the
// Overview's own, so a drill-down figure equals its aggregate. Pure (node --test).
import { arr, num, fmtUsd, fmtCompressed, fmtCompressedApprox, APPROX_SUFFIX } from '../runsShared.js'
import { kpiSubs } from './runSummary.js'

export const COST_SPLIT = [['cache_read', 'Cache read', '#22d3ee'], ['cache_write', 'Cache write', '#f59e0b'],
  ['input', 'Uncached input', '#a855f7'], ['output', 'Output', '#10b981']]

/** {tiles, split, splitTotal, turns, saved, cache} for the tab; empty pieces when the answer lacks them. */
export function costView(data) {
  const run = (data && data.run) || {}
  const k = kpiSubs(run)
  const split = (data && data.cost_split) || {}
  const splitTotal = COST_SPLIT.reduce((s, [key]) => s + num(split[key]), 0)
  const health = (data && data.cache_health) || {}
  const approx = num(run.total_compression_approx_requests)
  return {
    tiles: [
      { id: 'total', label: 'Total cost', value: fmtUsd(run.total_cost_usd), sub: k.cost.sub, title: k.cost.title },
      { id: 'misses', label: 'Cache misses', value: String(num(run.cache_misses)), sub: k.misses.sub, title: k.misses.title },
      { id: 'saved', label: 'Tokens saved', value: `${fmtCompressedApprox(run.total_compression_tokens_saved, approx)} tok`,
        sub: `est. ${fmtUsd(run.total_compression_usd_saved)} saved incl. subagents`,
        title: `${num(run.total_compression_tokens_added) ? `+${fmtCompressed(run.total_compression_tokens_added)} grew` : ''}${approx ? ` ${APPROX_SUFFIX}` : ''}`.trim() },
    ],
    split: COST_SPLIT.map(([key, label, color]) => ({ key, label, color, usd: fmtUsd(split[key]), pct: splitTotal > 0 ? Math.round((num(split[key]) / splitTotal) * 100) : 0, width: splitTotal > 0 ? (num(split[key]) / splitTotal) * 100 : 0 })),
    splitTotal,
    turns: arr(data && data.turns).map((t) => ({ turn: num(t.turn_seq), cost: fmtUsd(t.cost_usd), costValue: num(t.cost_usd), misses: num(t.cache_misses), requests: num(t.requests), approximate: !!t.cost_approximate })),
    cache: { status: health.status || '', misses: num(health.misses), cost: fmtUsd(health.miss_cost), cause: health.top_cause || '' },
    truncated: !!(data && data.truncated),
  }
}
