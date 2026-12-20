import React, { createContext, useContext, useEffect, useMemo, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { useStore } from '../../../store'
import { apiFetch } from '../../../api'
import useLoad from '../useLoad'
import { useCoalescedValue, usePolling } from '../usePolling'
import { HEAVY_HOURS } from '../../../ds/polling'
import { keepIfSame } from '../../../ds/keepWhileRefreshing'
import { overviewAttention, attentionSources } from '../../../ds/overviewAttention'
import { mayClaimAllClear } from '../../../ds/status'
import { stuckAttention, stuckUrl } from '../../../ds/stuckAlerts'
import { readPendingApprovals } from '../../../ds/approvalsView'
import { DEBUG_PATHS } from '../../../ds/debug'
import { seriesUrl, sparkValues, chartPoints, fmtMs, recordedTile } from '../../../ds/series'
import { evaluationTile, observabilityTile } from '../../../overviewTiles'
import { arr, num, fetchJson, errText, guardTileState } from '../../../runsShared'
import { useWsTo } from '../useHubBase'
import StatTile from '../StatTile'
import NeedsAttention from '../NeedsAttention'
import PlatformStrip from '../PlatformStrip'
import RunningNowSection from '../RunningNowSection'
import StaleAgents from '../StaleAgents'
import PathSplit, { CoverageTile } from '../PathSplit'
import Guide from '../Guide'
import InfoTip from '../InfoTip'
import { TrendCard, TrendTile } from '../Trend'
import LlmSpendPanel from '../../LlmSpendPanel'
import TopFixesPanel from '../../TopFixesPanel'
import { InsightTile, BudgetTile } from '../../../pages/Overview'
import { PipelineGraphCard } from '../../PipelineGraphCard'

/* The Overview's panels as dashboard panels. Each panel is the component the Classic Overview renders (imported, not rebuilt),
   fed by the same reads: <OverviewData range> performs the reads Classic's OverallOverview does (the same URLs, the same
   coalesced refresh) once for every panel that needs them. Range is the dashboard's global range (24h | 7d | 30d). */

const HOURS = { '24h': 24, '7d': 168, '30d': 720 }
const Ctx = createContext(null)
export const useOverviewData = () => useContext(Ctx)

export function OverviewData({ range = '24h', children }) {
  const debounced = useStore((s) => s.debouncedEventCount)
  const { ws } = useParams()
  const shared = useStore((s) => s.catalogContext && s.catalogContext.mode === 'shared')
  const wsTo = useWsTo()
  const hours = HOURS[range] || HOURS['24h']
  const win = HOURS[range] ? range : '24h'
  const tick = useCoalescedValue(debounced, hours >= HEAVY_HOURS)
  const since = useMemo(() => new Date(Date.now() - hours * 3600e3).toISOString(), [hours, tick])
  const [ov] = useLoad(() => fetchJson(`/api/overview?since=${encodeURIComponent(since)}`), [since], { swr: `/api/overview?window=${win}` })
  const [approvals, setApprovals] = useState(null)
  const [guardSummary, setGuardSummary] = useState(null)
  const [guardRestart, setGuardRestart] = useState(null)
  const [guardErr, setGuardErr] = useState({ summary: '', restart: '' })
  const [alerts, setAlerts] = useState(null)
  const [stuck, setStuck] = useState(null)
  const [held, setHeld] = useState(null)
  const [srcFail, setSrcFail] = useState({})
  const [trends, setTrends] = useState({})
  const [selected, setSelected] = useState(null)
  const [fired, setFired] = useState(null)

  useEffect(() => {
    let dead = false
    readPendingApprovals(apiFetch).then((x) => { if (!dead) setApprovals((c) => keepIfSame(c, x)) }).catch((e) => { if (!dead) setApprovals({ error: errText(e) }) })
    return () => { dead = true }
  }, [debounced])
  useEffect(() => {
    let dead = false
    fetchJson('/api/guard/summary?days=7')
      .then((x) => { if (!dead) { setGuardSummary((c) => keepIfSame(c, x)); setGuardErr((e) => ({ ...e, summary: '' })) } })
      .catch((e) => { if (!dead) setGuardErr((c) => ({ ...c, summary: errText(e) })) })
    return () => { dead = true }
  }, [debounced])
  usePolling(() => fetchJson(stuckUrl('open')).then((x) => { setStuck((c) => keepIfSame(c, x)); setSrcFail((f) => (f.stuck ? { ...f, stuck: false } : f)) }, (e) => { setStuck(null); setSrcFail((f) => ({ ...f, stuck: true })); throw e }), 30000)
  usePolling(() => fetchJson('/api/guard/restart')
    .then((x) => { setGuardRestart((c) => keepIfSame(c, x)); setGuardErr((e) => ({ ...e, restart: '' })) })
    .catch((e) => { setGuardErr((c) => ({ ...c, restart: errText(e) })); throw e }), 15000)
  useEffect(() => {
    let dead = false
    fetchJson('/api/quality-alerts?limit=20').then((x) => { if (!dead) { setAlerts((c) => keepIfSame(c, Array.isArray(x) ? x : null)); setSrcFail((f) => (f.alerts ? { ...f, alerts: false } : f)) } }).catch(() => { if (!dead) setSrcFail((f) => ({ ...f, alerts: true })) })
    return () => { dead = true }
  }, [since])
  useEffect(() => {
    let dead = false
    apiFetch(DEBUG_PATHS.paused).then((r) => (r.ok ? r.json() : null)).then((x) => { if (!dead) { setHeld((c) => keepIfSame(c, Array.isArray(x && x.paused) ? x.paused : null)); setSrcFail((f) => { const bad = !Array.isArray(x && x.paused); return f.held === bad ? f : { ...f, held: bad } }) } }).catch(() => { if (!dead) setSrcFail((f) => ({ ...f, held: true })) })
    return () => { dead = true }
  }, [debounced])
  useEffect(() => {
    let dead = false
    setTrends({}) // flicker-ok: the window changed, the old window's trend is not this one's
    for (const m of ['latency', 'evaluation', 'overhead', 'anomalies', 'held']) {
      fetchJson(seriesUrl(m, win)).then((x) => { if (!dead) setTrends((t) => ({ ...t, [m]: x })) }).catch(() => {})
    }
    return () => { dead = true }
  }, [win, tick])
  const firedKey = selected ? `${selected}|${win}` : ''
  useEffect(() => {
    if (!selected) return undefined
    let dead = false
    fetchJson(`/api/trace/fired?component=${encodeURIComponent(selected)}&since=${encodeURIComponent(since)}`)
      .then((x) => { if (!dead) setFired({ key: firedKey, data: x }) })
      .catch((e) => { if (!dead) setFired({ key: firedKey, error: errText(e) }) })
    return () => { dead = true }
  }, [selected, since]) // eslint-disable-line react-hooks/exhaustive-deps -- firedKey derives from both

  const data = ov.data
  const err = data ? null : (ov.error || null)
  const attention = useMemo(() => [...stuckAttention(stuck, wsTo), ...overviewAttention({ data, guardSummary, alerts, held, approvals, scope: ws || 'default', window: win })], [data, guardSummary, alerts, held, approvals, ws, win, stuck]) // eslint-disable-line react-hooks/exhaustive-deps
  const sources = useMemo(() => attentionSources({ data, dataError: err, approvals, guardSummary, guardError: guardErr.summary, alerts, held, stuck, failed: srcFail }), [data, err, approvals, guardSummary, guardErr.summary, alerts, held, stuck, srcFail])
  const value = { data, err, win, since, tick, attention, sources, guardSummary, guardRestart, guardErr, trends, selected, setSelected, fired: fired && fired.key === firedKey ? fired : null, shared, ws, allRead: mayClaimAllClear(sources), loading: !data && !err }
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>
}

const needs = (d) => (d && d.data ? d : null)

export function PlatformStripPanel() { return <PlatformStrip /> }
export function NeedsAttentionPanel() {
  const d = useOverviewData()
  return needs(d) ? <NeedsAttention items={d.attention} sources={d.sources} /> : null
}
export function AttentionOutcome() {
  const d = useOverviewData()
  if (!needs(d)) return null
  return <Link to="#needs-attention-panel" className="glass-card p-4 hover:border-cyan-400/40 block"><span className="block cc-text-meta text-gray-300">Decisions and findings</span><strong className="block text-2xl tabular-nums text-white">{d.attention.length.toLocaleString()}</strong></Link>
}
export function RunningNowPanel() {
  const d = useOverviewData()
  return <RunningNowSection quietFallback={d && d.data ? <StaleAgents variant="count" /> : null} />
}
export function GuardTilePanel() {
  const d = useOverviewData()
  if (!needs(d)) return null
  return (
    <Link to="/guard" className="block hover:ring-1 hover:ring-cyan-500/30 rounded-xl" aria-label="Guard">
      <StatTile label="Guard" {...guardTileState(d.guardSummary, d.guardErr.summary, d.guardRestart, d.guardErr.restart)}
        guide={{ answers: 'Warnings and blocks this week, and whether a restart is safe', watch: 'warnings; a block is the rules working', healthy: !!d.guardSummary && !d.guardErr.summary && !num(d.guardSummary.warnings), action: { label: 'Open Safety', to: '/guard' } }} />
    </Link>
  )
}
export function EvaluationPanel() {
  const d = useOverviewData()
  if (!needs(d)) return null
  return <InsightTile label="Evaluation" model={evaluationTile(d.data.evaluation)} testid="evaluation-tile" trend={{ values: sparkValues(d.trends.evaluation), higherIsBetter: true }} />
}
export function ObservabilityPanel() {
  const d = useOverviewData()
  if (!needs(d)) return null
  return <InsightTile label="Observability" model={observabilityTile(d.data.observability)} testid="observability-tile" trend={{ values: sparkValues(d.trends.latency, 'p95'), higherIsBetter: false }} />
}
export function OriginCoveragePanel() {
  const d = useOverviewData()
  return needs(d) ? <CoverageTile coverage={d.data.origin_coverage} /> : null
}
export function PathSplitPanel() {
  const d = useOverviewData()
  return d ? <PathSplit since={d.since} refreshKey={d.tick} /> : null
}
export function LlmSpendPanelWidget() {
  const d = useOverviewData()
  return <LlmSpendPanel refreshKey={d ? d.tick : 0} alsoFiltered={['the cache-hit trend (the Cache hit rate figure is not)']} />
}
export function TopFixesWidget() {
  const d = useOverviewData()
  return <TopFixesPanel refreshKey={d ? d.tick : 0} />
}

/* The three recorded-fact trend tiles and the overhead card of Classic's Trends section (what the proxy adds, anomalies and
   held requests per day). Until a series has rows they say "Not recorded yet" with their capture-register id. */
function useRecorded(kind) {
  const d = useOverviewData()
  return recordedTile(kind, d && d.trends ? d.trends[kind] : null)
}
export function TrendOverheadTile() {
  const t = useRecorded('overhead')
  return <TrendTile testid="trend-overhead" title="Added by AgentQila, P95" noData="overview.overhead-trend" value={t.value} values={t.values} higherIsBetter={false}
    guide={{ answers: 'How much time does AgentQila add?', watch: 'P95 above 40 ms', action: { label: 'Open Overview', to: '/' }, healthy: t.healthy }} />
}
export function TrendAnomaliesTile() {
  const t = useRecorded('anomalies')
  return <TrendTile testid="trend-anomalies" title="Anomalies per day" noData="overview.anomalies-trend" value={t.value} values={t.values} higherIsBetter={false}
    guide={{ answers: 'Are more agents behaving unusually?', watch: 'more than 3 per day (suppressed detections not counted)', action: { label: 'Open Incidents', to: '/incidents' }, healthy: t.healthy }} />
}
export function TrendHeldTile() {
  const t = useRecorded('held')
  return <TrendTile testid="trend-held" title="Held requests per day" noData="overview.held-trend" value={t.value} values={t.values} higherIsBetter={false}
    guide={{ answers: 'Are requests piling up in debug?', watch: 'held longer than 10 minutes', action: { label: 'Open Debug', to: '/debug' }, healthy: t.healthy }} />
}
export function TrendOverheadCard() {
  const d = useOverviewData()
  const t = useRecorded('overhead')
  const pts = chartPoints(d && d.trends ? d.trends.overhead : null).filter((p) => p.p95 > 0)
  return <TrendCard title="Added latency by AgentQila (proxy only)" noData={pts.length ? undefined : 'overview.overhead-trend'}
    series="pct" points={pts} unit=" ms" fmt={(v) => fmtMs(v)} rangeLabel={d ? d.win : undefined} range={d ? d.win : undefined}
    guide={{ answers: 'How much time does AgentQila add?', watch: 'P95 above 40 ms', action: { label: 'Open Overview', to: '/' }, healthy: t.healthy }} />
}

/* "Pipeline across runs": the graph of Classic (TraceFlowGraph over /api/overview's graph) and the "where did this component act" list. */
export function PipelineGraphPanel() {
  const d = useOverviewData()
  if (!needs(d)) return null
  const g = d.data.graph || {}
  return (
    <PipelineGraphCard nodes={arr(g.nodes)} requests={g.requests} selected={d.selected} onSelect={d.setSelected} fired={d.fired} />
  )
}

/* The workspace budget tile of Classic (shared mode inside a workspace): the dashboard's budget stat is replaced by it, because
   its spent / limit / forecast / reset come from the workspace budget route, not from a metric. */
export function BudgetOverride({ spec }) {
  const d = useOverviewData()
  return d && d.shared && d.ws ? <BudgetTile ws={d.ws} refreshKey={d.tick} /> : null
}

export const OVERVIEW_PANELS = {
  platform_strip: PlatformStripPanel,
  needs_attention: NeedsAttentionPanel,
  attention_count: AttentionOutcome,
  running_now: RunningNowPanel,
  guard_tile: GuardTilePanel,
  evaluation_tile: EvaluationPanel,
  observability_tile: ObservabilityPanel,
  origin_coverage: OriginCoveragePanel,
  path_split: PathSplitPanel,
  llm_spend: LlmSpendPanelWidget,
  top_fixes: TopFixesWidget,
  pipeline_graph: PipelineGraphPanel,
  trend_overhead: TrendOverheadTile,
  trend_anomalies: TrendAnomaliesTile,
  trend_held: TrendHeldTile,
  trend_card_overhead: TrendOverheadCard,
}
