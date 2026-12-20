import React, { useMemo } from 'react'
import RecordedEvaluations from './RecordedEvaluations'
import { Link, useSearchParams } from 'react-router-dom'
import useLoad from './ds/useLoad'
import StatTile from './ds/StatTile'
import InfoTip from './ds/InfoTip'
import UpdatedAgo from './ds/UpdatedAgo'
import { TrendChart } from './ds/Trend'
import { fetchJson } from '../runsShared'
import { seriesUrl, chartPoints, spanHours } from '../ds/series'
import { pageScope, scopedUrl, isCounted } from '../ds/scopeBehind'
import { tabHref } from '../ds/pageTabs'
import { dashboardTiles, dashboardState, TRUST_TEXT, EMPTY_LINE, ERROR_LINE } from '../ds/qualityDashboard'

const TAB_LABEL = { dashboard: 'scored runs', reliability: 'Reliability', checks: 'Checks' }
const TRUST_TONE = { measured: 'text-green-300 border-green-400/40', estimated: 'text-cyan-300 border-cyan-400/40', partial: 'text-amber-300 border-amber-400/40', stale: 'text-amber-300 border-amber-400/40', unavailable: 'text-gray-400 border-white/20' }

export function TrustLabel({ trust }) {
  return <span className={`px-1.5 py-0.5 rounded border cc-text-meta font-mono ${TRUST_TONE[trust] || TRUST_TONE.unavailable}`} data-testid={`trust-${trust}`}>{TRUST_TEXT[trust] || 'Unavailable'}</span>
}

/** One line + the one next step (empty and error states). */
export function DashLine({ line, base, testid }) {
  return (
    <p className="text-sm font-mono text-gray-300" data-testid={testid} role="status">
      {line.text} <Link to={tabHref({ mode: 'path', base, id: line.tab, defaultId: 'dashboard' })} className="text-cyan-300 hover:underline">{line.next} →</Link>
    </p>
  )
}

/** The view, given the loads (pure of fetching, so it renders from sample data in tests). */
export function QualityDashboardView({ base, loads, overview, range = '24h' }) {
  const state = dashboardState(loads)
  if (state === 'loading') return <div className="text-xs text-cyan-400 font-mono animate-pulse" data-testid="qdash-loading">Loading what is observed…</div>
  if (state === 'error') return <DashLine line={ERROR_LINE} base={base} testid="qdash-error" />
  if (state === 'empty') return <DashLine line={EMPTY_LINE} base={base} testid="qdash-empty" />
  const tiles = dashboardTiles({ ...loads, overview })
  const tr = loads.tr && loads.tr.data
  return (
    <div className="space-y-4" data-testid="quality-dashboard">
      <div className="cc-text-meta font-mono text-gray-500">Observed in real runs <InfoTip label="What this dashboard shows">Figures from live traffic in the chosen range: scored calls, their average score, request failures, drift alerts and judge calibration. Trends compare the later half of the window with its earlier half. Each tile opens the tab that holds the detail. Offline datasets and experiments are on the Offline evaluation page.</InfoTip></div>
      <UpdatedAgo loads={[loads.ev, loads.rel]} />
      <div className="grid grid-cols-2 lg:grid-cols-5 gap-3">
        {tiles.map((t) => (
          <div key={t.id} className="min-w-0" data-testid={`qdash-tile-${t.id}`}>
            <StatTile label={<>{t.label} {t.tip ? <InfoTip label={`About ${t.label}`}>{t.tip}</InfoTip> : null}</>} value={t.value} sub={t.sub} badge={<TrustLabel trust={t.trust} />} trend={t.trend}
              tone={t.trust === 'unavailable' ? 'text-gray-400' : 'text-white'} view={{ to: tabHref({ mode: 'path', base, id: t.tab, defaultId: 'dashboard' }), label: `Open ${TAB_LABEL[t.tab]}` }} />
          </div>
        ))}
      </div>
      <div className="glass-card p-4" data-testid="qdash-trend">
        <h3 className="text-sm font-bold text-white mb-1">Average score over time <TrustLabel trust="estimated" /></h3>
        <TrendChart points={chartPoints(tr)} range={range} spanHours={spanHours(tr)} higherIsBetter />
      </div>
    </div>
  )
}

// The reads are the Results (Evaluation runtime) and Reliability tabs' own, with the same URLs and swr keys: one request serves both.
export default function QualityDashboard({ base, overview }) {
  const [params] = useSearchParams()
  const scope = useMemo(() => pageScope(params, '24h'), [params])
  const range = scope.range
  const counted = isCounted(scope)
  const key = scopedUrl('', scope)
  const evUrl = scopedUrl(`/api/evaluation?range=${range}`, scope)
  const trUrl = scopedUrl(seriesUrl('evaluation', range), scope)
  const relUrl = scopedUrl(`/api/reliability?range=${range}`, scope)
  const errUrl = scopedUrl(seriesUrl('errors', range), scope)
  const [ev] = useLoad(() => fetchJson(evUrl), [range, key], { swr: evUrl })
  const [al] = useLoad(() => (counted ? Promise.resolve(null) : fetchJson(`/api/quality-alerts?limit=20&range=${range}`)), [counted, range], { soft: null })
  const [tr] = useLoad(() => fetchJson(trUrl), [range, key], { soft: null, swr: trUrl })
  const [rel] = useLoad(() => fetchJson(relUrl), [range, key], { swr: relUrl })
  const [err] = useLoad(() => fetchJson(errUrl), [range, key], { soft: null, swr: errUrl })
  return <><RecordedEvaluations /><QualityDashboardView base={base} loads={{ ev, al, tr, rel, err }} overview={overview} range={range} /></>
}
