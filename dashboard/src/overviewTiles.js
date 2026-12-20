// View models of the Overview "Evaluation" and "Observability" tiles. The server decides `state` and `watch`
// (Rust, cc-observe overview_tiles); this only formats. A tile with no data says so, never a green zero.
const n = (x) => (typeof x === 'number' && Number.isFinite(x) ? x : 0)
const has = (x) => typeof x === 'number' && Number.isFinite(x)

const TONE = { ok: 'text-white', watch: 'text-amber-300', act: 'text-red-300', needs_data: 'text-gray-400' }

export function ms(x) {
  if (!has(x)) return '—'
  return x >= 1000 ? `${(x / 1000).toFixed(x >= 10000 ? 0 : 1)} s` : `${Math.round(x)} ms`
}

export function evaluationTile(ev) {
  if (!ev || typeof ev !== 'object') return null
  const state = ev.state || (has(ev.avg_score) ? 'ok' : 'needs_data')
  const scored = n(ev.scored)
  const calls = n(ev.calls)
  const value = has(ev.avg_score) && scored ? `${Math.round(ev.avg_score * 100)} / 100` : 'needs data'
  const drift = ev.drift_agents === null || ev.drift_agents === undefined ? 'drift not checked for this view'
    : ev.drift_agents > 0 ? `${ev.drift_agents} drift alert${ev.drift_agents === 1 ? '' : 's'}` : 'no drift alert'
  const cov = calls ? ` (${Math.round(n(ev.coverage_pct))}%)` : ''
  return {
    state, tone: TONE[state] || TONE.ok, value,
    sub: scored ? `scored ${scored.toLocaleString('en-US')} of ${calls.toLocaleString('en-US')} LLM calls${cov} · ${drift} · estimate` : `not scored · ${calls.toLocaleString('en-US')} LLM calls in window`,
    watch: ev.watch || '', to: '/quality/results', action: 'Evaluation',
  }
}

export function observabilityTile(ob) {
  if (!ob || typeof ob !== 'object') return null
  const state = ob.state || (has(ob.ok_pct) ? 'ok' : 'needs_data')
  const value = has(ob.ok_pct) ? `${ob.ok_pct}% ok` : 'needs data'
  const lat = has(ob.p95_ms)
    ? `p95 ${ms(ob.p95_ms)}${has(ob.p50_ms) ? ` · p50 ${ms(ob.p50_ms)}` : ''}${has(ob.p99_ms) ? ` · p99 ${ms(ob.p99_ms)}` : ''}`
    : 'no latency recorded'
  return {
    state, tone: TONE[state] || TONE.ok, value,
    sub: `${n(ob.requests).toLocaleString('en-US')} traced requests · ${n(ob.errors)} with a pipeline error · ${lat}`,
    watch: ob.watch || '', to: '/quality/reliability', action: 'Reliability',
  }
}
