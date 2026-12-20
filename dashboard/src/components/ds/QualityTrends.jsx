import React, { useState, useEffect } from 'react'
import { Link } from 'react-router-dom'
import useLoad from './useLoad'
import { useWsTo } from './useHubBase'
import { fetchJson } from '../../runsShared'
import * as q from '../../ds/qualityTrends'

const TONE = {
  ok: 'border-emerald-400/50 bg-emerald-400/10 text-emerald-300', warn: 'border-amber-400/50 bg-amber-400/10 text-amber-300',
  bad: 'border-red-400/50 bg-red-400/10 text-red-300', muted: 'border-white/20 bg-white/5 text-gray-300',
}
const SHAPE = { ok: '●', warn: '▲', bad: '■', muted: '◌' }
const SEL = 'bg-transparent border border-white/20 rounded px-2 py-1 text-xs text-gray-100'

/** One small chart: the metric's line (broken at gaps, never interpolated), the floor as a dashed line, n as faded bars. Pure SVG:
 *  the colours are tokens so it follows light and dark; hollow dots have fewer than the minimum observations. */
export function TrendChart({ trend, label }) {
  const m = q.chartModel(trend)
  if (m.empty) return <div className="h-[120px] flex items-center justify-center cc-text-label text-gray-500 border border-dashed border-white/10 rounded" data-testid="trend-empty">{(trend && trend.reason) || 'No observation in this window.'}</div>
  const desc = q.chartCaption(trend)
  return (
    <svg viewBox={`0 0 ${m.w} ${m.h}`} className="w-full h-auto" role="img" aria-label={`${label} over time. ${desc}`} data-testid="trend-chart">
      {m.ticks.map(t => (
        <g key={t.label}><line x1={m.left} x2={m.w - m.right} y1={t.y} y2={t.y} stroke="currentColor" className="text-white/10" strokeWidth="1" />
          <text x={m.left - 4} y={t.y + 3} textAnchor="end" fontSize="9" className="fill-gray-500">{t.label}</text></g>
      ))}
      {m.bars.map((b, i) => <rect key={i} x={b.x} y={b.y} width={b.w} height={b.h} rx="2" className="fill-gray-400" opacity="0.22"><title>{`n = ${b.n}`}</title></rect>)}
      {m.threshold ? (
        <g data-testid="trend-threshold"><line x1={m.left} x2={m.w - m.right} y1={m.threshold.y} y2={m.threshold.y} strokeDasharray="4 3" strokeWidth="1.5" className="stroke-amber-400" />
          <text x={m.w - m.right} y={m.threshold.y - 3} textAnchor="end" fontSize="9" className="fill-amber-300">floor {Math.round(m.threshold.floor * 100)}</text></g>
      ) : null}
      {m.segments.map((d, i) => <path key={i} d={d} fill="none" strokeWidth="2" strokeLinejoin="round" strokeLinecap="round" className="stroke-cyan-300" />)}
      {m.dots.map(d => (
        <circle key={d.i} cx={d.x} cy={d.y} r="3.2" strokeWidth="2" className={`stroke-cyan-300 ${d.low ? 'fill-transparent' : 'fill-cyan-300'}`}>
          <title>{`${d.t.slice(0, 10)}${d.partial ? ' (so far)' : ''}: ${Math.round(d.value * 1000) / 10} % (n=${d.n}${d.low ? ', below the minimum sample' : ''})`}</title>
        </circle>
      ))}
      <text x={m.left} y={m.h - 4} fontSize="9" className="fill-gray-500">{m.firstT.slice(5, 10)}</text>
      <text x={m.w - m.right} y={m.h - 4} textAnchor="end" fontSize="9" className="fill-gray-500">{m.lastT.slice(5, 10)} UTC</text>
    </svg>
  )
}

export function TrendCard({ item, trend, to }) {
  const badge = q.decisionBadge(trend)
  const alert = q.alertLabel(trend && trend.alert)
  const th = (trend && trend.threshold) || {}
  return (
    <article className="glass-card p-3 space-y-2" aria-label={item.label} data-testid={`trend-${item.metric}`}>
      <div className="flex items-center gap-2 flex-wrap">
        <h4 className="text-xs font-bold text-white flex-1 min-w-[6rem]">{item.label}</h4>
        <span className={`px-1.5 py-0.5 rounded-full border cc-text-label font-mono ${TONE[badge.tone]}`} data-testid="trend-badge" title={badge.text}>{SHAPE[badge.tone]} {badge.label}</span>
        {alert ? <span className="px-1.5 py-0.5 rounded-full border border-white/20 cc-text-label font-mono text-gray-300" data-testid="trend-alert">{alert}</span> : null}
      </div>
      {trend ? <TrendChart trend={trend} label={item.label} /> : <div className="h-[120px] cc-text-label text-gray-500">Loading…</div>}
      <p className="cc-text-label text-gray-300 break-words" data-testid="trend-caption">{trend ? q.chartCaption(trend) : ''}</p>
      {trend && trend.decision && trend.decision.decision !== 'ok' ? <p className="cc-text-label text-gray-400 break-words" data-testid="trend-why">{trend.decision.explanation}</p> : null}
      <div className="flex gap-3 flex-wrap cc-text-label">
        {trend && trend.links ? <Link to={to(trend.links.failing_runs)} className="text-cyan-300 hover:underline">See the failing runs</Link> : null}
        {!th.enabled ? <Link to={to('/settings/evaluation')} className="text-cyan-300 hover:underline">Set a threshold</Link> : null}
      </div>
    </article>
  )
}

// Quality > Results: one small chart per metric for an agent (or the whole workspace), 28 days in UTC days, with the threshold line,
// the sample size as faded bars, the alert state, and the existing drift check below. Decisions are the server's.
export default function QualityTrends() {
  const to = useWsTo()
  const [agent, setAgent] = useState('')
  const [window, setWindow] = useState('28d')
  const [view] = useLoad(() => fetchJson('/api/settings/evaluation/quality'), [], { soft: null })
  const [agents] = useLoad(() => fetchJson('/api/eval/production?hours=720').then(b => [...new Set((b.groups || []).map(g => g.agent).filter(Boolean))].sort()), [], { soft: [] })
  const [trends, setTrends] = useState({})
  const [drift] = useLoad(() => fetchJson(`/api/eval/drift?hours=24&baseline_days=7${agent ? `&agent=${encodeURIComponent(agent)}` : ''}`), [agent], { soft: null })
  const metrics = view.data ? q.metricList(view.data) : []
  const key = metrics.map(m => m.metric).join(',')
  useEffect(() => {
    let live = true
    setTrends({})
    metrics.forEach(m => {
      fetchJson(q.trendUrl({ metric: m.metric, agent, window })).then(t => { if (live) setTrends(s => ({ ...s, [m.metric]: t })) })
        .catch(e => { if (live) setTrends(s => ({ ...s, [m.metric]: { metric: m.metric, points: [], threshold: {}, decision: null, reason: String((e && e.message) || e) } })) })
    })
    return () => { live = false }
  }, [key, agent, window]) // eslint-disable-line react-hooks/exhaustive-deps
  const cards = q.multiples(view.data || { metrics: [] }, Object.values(trends))
  const drifting = (drift.data && drift.data.drifting) || []
  return (
    <section className="space-y-3" aria-label="Quality trends" data-testid="quality-trends">
      <div className="flex items-center gap-3 flex-wrap">
        <h3 className="text-sm font-bold text-white flex-1">Quality trends</h3>
        <label className="text-xs text-gray-300 inline-flex items-center gap-2">Agent
          <select aria-label="Agent" className={SEL} value={agent} onChange={e => setAgent(e.target.value)}>
            <option value="">Whole workspace</option>
            {(agents.data || []).map(a => <option key={a} value={a}>{a}</option>)}
          </select></label>
        <label className="text-xs text-gray-300 inline-flex items-center gap-2">Window
          <select aria-label="Trend window" className={SEL} value={window} onChange={e => setWindow(e.target.value)}>
            {['7d', '28d', '90d'].map(w => <option key={w} value={w}>Last {w}</option>)}
          </select></label>
      </div>
      <p className="cc-text-label text-gray-400">One point per UTC day. A day with no observation is a gap, not zero. Faded bars show how many observations each point rests on; a hollow dot has fewer than the minimum sample.</p>
      {view.error && !view.data ? <p className="text-xs text-amber-300" role="status">The trends could not be read: {view.error}</p> : null}
      <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
        {cards.map(c => <TrendCard key={c.metric} item={c} trend={c.trend} to={to} />)}
      </div>
      <div className="glass-card p-3" data-testid="drift-view" aria-label="Drift">
        <h4 className="text-xs font-bold text-white mb-1">Drift of judged scores</h4>
        {drift.data ? (drifting.length ? (
          <ul className="text-xs text-gray-200 space-y-1">{drifting.map((d, i) => (
            <li key={i}>{d.agent_id || 'unknown agent'}: {d.metric} fell from {Number(d.baseline_avg).toFixed(2)} to {Number(d.recent_avg).toFixed(2)} (n={d.recent_count} against {d.baseline_count})</li>))}</ul>
        ) : <p className="text-xs text-gray-400">No judged metric drifted over the last {drift.data.window_hours} h against the previous {drift.data.baseline_days} days (at least {drift.data.min_samples} scores are needed in each).</p>)
          : <p className="text-xs text-gray-500">{drift.error ? `Drift could not be read: ${drift.error}` : 'Loading…'}</p>}
      </div>
    </section>
  )
}
