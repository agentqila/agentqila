// The per-model table on the LLM spend panel: formatting only. Every figure (share, hit rate, cost per call,
// percentiles, the concentration verdict, the savings note) is computed server side by the Rust core.
import { modelThinking, speedShort } from './thinkingTime.js'

const usd = v => `$${(v || 0).toFixed(2)}`
const compact = v => (v || 0) >= 1e6 ? `${(v / 1e6).toFixed(1)}M` : (v || 0) >= 1e3 ? `${(v / 1e3).toFixed(0)}K` : `${v || 0}`
const full = v => (v || 0).toLocaleString('en-US')
const secs = ms => `${(ms / 1000).toFixed(1)}s`
const NOT_RECORDED = 'not recorded'  // the database had no timed calls for this model
const UNKNOWN = '—'                  // the server did not send the figure (an older core)

export const CONCENTRATION_TITLE = 'over 60% of spend on one model'

// A latency figure: the value when measured; "not recorded" only when the server says no call was timed
// (timed_requests is 0); "—" when the field is simply missing.
function latency(m, ms) {
  if (ms != null) return secs(ms)
  return m.timed_requests === 0 ? NOT_RECORDED : UNKNOWN
}

export function modelRows(models) {
  return (models || []).map((m, i) => {
    // `unpriced` comes from the core; an older core only sends `priced`.
    const unpriced = m.unpriced != null ? !!m.unpriced : (m.priced === false && !m.cost)
    const concentrated = !!m.concentrated  // the verdict is the backend's; no threshold here
    const sv = m.cache_savings || 0
    const note = m.savings_note || ''
    const unpricedCalls = m.unpriced_requests || 0
    const p50 = latency(m, m.p50_ms), p95 = latency(m, m.p95_ms)
    return {
      key: `${m.model || 'unknown'}#${i}`,
      model: m.model || 'unknown',
      calls: String(m.requests || 0),
      spent: unpriced ? 'unpriced' : usd(m.cost),
      partlyUnpriced: !unpriced && unpricedCalls > 0 ? `${unpricedCalls} of ${m.requests || 0} calls unpriced` : '',
      spentTitle: concentrated ? CONCENTRATION_TITLE : '',
      share: m.share == null ? UNKNOWN : `${(m.share * 100).toFixed(1)}%`,
      flag: concentrated ? CONCENTRATION_TITLE : '',
      flagSr: concentrated ? `Concentration flag: ${CONCENTRATION_TITLE}` : '',
      hitRate: m.cache_hit_rate == null ? UNKNOWN : `${Math.round(m.cache_hit_rate * 100)}%`,
      avgCost: m.avg_cost_per_call == null ? UNKNOWN : `$${m.avg_cost_per_call.toFixed(4)}`,
      tokens: {
        input: compact(m.input_tokens), output: compact(m.output_tokens),
        cacheRead: compact(m.cache_read_tokens), cacheWrite: compact(m.cache_write_tokens),
        title: `in ${full(m.input_tokens)} · out ${full(m.output_tokens)} · cache read ${full(m.cache_read_tokens)} · cache write ${full(m.cache_write_tokens)}`,
      },
      p50, p95,
      thinking: modelThinking(m),  // { text, sr, estimated }: '—' when an older core sends no thinking fields
      thinkingSpeed: speedShort(m.thinking_basis, m.speed_basis, m.speed_samples),
      latency: p50 === p95 ? p50 : `${p50} / ${p95}`,  // one "not recorded" (or one "—"), never two
      savings: sv < 0 ? `-${usd(-sv)}` : usd(sv),
      savingsTone: unpriced ? 'neutral' : sv < 0 ? 'warn' : 'good',
      savingsNote: note,
      savingsSr: note ? `Why savings are negative: ${note}` : '',
      unpriced,
    }
  })
}
