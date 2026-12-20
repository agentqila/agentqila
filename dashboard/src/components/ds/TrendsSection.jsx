import React from 'react'
import Guide from './Guide'
import InfoTip from './InfoTip'
import { TrendCard, TrendTile } from './Trend'
import { sparkValues, chartPoints, spanHours, fmtMs, latest, recordedTile } from '../../ds/series'

export const WIN_LABEL = { '24h': '24 hours', '7d': '7 days', '30d': '30 days' }

/* Trends: four tiles and two full charts. Provider latency comes from /api/series?metric=latency; what the proxy adds,
   anomalies per day and held requests per day are not recorded yet and say so (ds/noData). */
export default function TrendsSection({ win, trends, onRange }) {
  const lat = trends.latency
  const p95 = sparkValues(lat, 'p95')
  const last = latest(lat, 'p95')
  const ovh = recordedTile('overhead', trends.overhead)
  const anom = recordedTile('anomalies', trends.anomalies)
  const held = recordedTile('held', trends.held)
  const ovhPoints = chartPoints(trends.overhead).filter((p) => p.p95 > 0)
  return (
    <section className="space-y-3" aria-label="Trends" data-testid="overview-trends">
      <div>
        <h2 className="text-sm font-bold text-white">Trends</h2>
        <div className="cc-text-meta font-mono text-gray-500">Window vs the one before <InfoTip label="What the trends compare">The window against the one before it.</InfoTip></div>
      </div>
      <Guide answers="Are speed, anomalies and held requests moving the wrong way?" watch="any tile marked Worsening" healthy={false} action={{ label: 'Open Runs', to: '/runs' }} />
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <TrendTile testid="trend-latency" title="Request latency, P95 (provider)" value={last === null ? '' : fmtMs(last)} values={p95} higherIsBetter={false}
          guide={{ answers: 'Is the provider getting slower?', watch: 'P95 worsening for 2 days', action: { label: 'Open the slowest runs', to: '/runs?sort=cost' } }} />
        <TrendTile testid="trend-overhead" title="Added by AgentQila, P95" noData="overview.overhead-trend" value={ovh.value} values={ovh.values} higherIsBetter={false}
          guide={{ answers: 'How much time does AgentQila add?', watch: 'P95 above 40 ms', action: { label: 'Open Overview', to: '/' }, healthy: ovh.healthy }} />
        <TrendTile testid="trend-anomalies" title="Anomalies per day" noData="overview.anomalies-trend" value={anom.value} values={anom.values} higherIsBetter={false}
          guide={{ answers: 'Are more agents behaving unusually?', watch: 'more than 3 per day (suppressed detections not counted)', action: { label: 'Open Incidents', to: '/incidents' }, healthy: anom.healthy }} />
        <TrendTile testid="trend-held" title="Held requests per day" noData="overview.held-trend" value={held.value} values={held.values} higherIsBetter={false}
          guide={{ answers: 'Are requests piling up in debug?', watch: 'held longer than 10 minutes', action: { label: 'Open Debug', to: '/debug' }, healthy: held.healthy }} />
      </div>
      <TrendCard title="Request latency, P95 (provider)" series="pct" points={chartPoints(lat)} spanHours={spanHours(lat)} unit=" ms"
        fmt={(v) => fmtMs(v)} rangeLabel={WIN_LABEL[win]} range={win} onRange={onRange}
        guide={{ answers: 'Is the provider getting slower?', watch: 'P95 worsening for 2 days', action: { label: 'Open the slowest runs', to: '/runs?sort=cost' } }} />
      <TrendCard title="Added latency by AgentQila (proxy only)" noData={ovhPoints.length ? undefined : 'overview.overhead-trend'}
        series="pct" points={ovhPoints} spanHours={spanHours(trends.overhead)} unit=" ms" fmt={(v) => fmtMs(v)} rangeLabel={WIN_LABEL[win]} range={win} onRange={onRange}
        guide={{ answers: 'How much time does AgentQila add?', watch: 'P95 above 40 ms', action: { label: 'Open Overview', to: '/' }, healthy: ovh.healthy }} />
    </section>
  )
}
