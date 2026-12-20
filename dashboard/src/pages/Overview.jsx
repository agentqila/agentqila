import TrustBadge from '../components/ds/TrustBadge'
import PageFrame from '../components/ds/PageFrame'
import { OnboardingBanner } from '../components/ds/Onboarding'
import { safetyNote, scopeNote, OK_PCT_NOTE, PRICE_NOTE } from '../ds/honestLabels'
import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useParams, useLocation } from 'react-router-dom'
import { clientsFromSearch, clientsParam, readUsage, usageView } from '../ds/clientFilter'
import { keepIfSame } from '../ds/keepWhileRefreshing'
import { useStore } from '../store'
import useLoad from '../components/ds/useLoad'
import UpdatedAgo from '../components/ds/UpdatedAgo'
import { asOfText } from '../ds/asOf'
import { useCoalescedValue, usePolling } from '../components/ds/usePolling'
import { HEAVY_HOURS } from '../ds/polling'
import StatusBadge from '../components/ds/StatusBadge'
import { budgetBadge, money, reasonText, resetsText } from '../ds/cost'
import { wsApi } from '../workspaceApi'
import StatTile from '../components/ds/StatTile'
import Guide from '../components/ds/Guide'
import InfoTip from '../components/ds/InfoTip'
import NeedsAttention from '../components/ds/NeedsAttention'
import RunningNowSection from '../components/ds/RunningNowSection'
import StaleAgents from '../components/ds/StaleAgents'
import { overviewAttention, attentionSources } from '../ds/overviewAttention'
import { mayClaimAllClear } from '../ds/status'
import PlatformStrip from '../components/ds/PlatformStrip'
import { stuckAttention, stuckUrl } from '../ds/stuckAlerts'
import { useWsTo } from '../components/ds/useHubBase'
import { readPendingApprovals } from '../ds/approvalsView'
import { cacheHitSeries } from '../ds/trend'
import { TrendCard, TrendTile } from '../components/ds/Trend'
import NoData from '../components/ds/NoData'
import { seriesUrl, sparkValues, chartPoints, spanHours, fmtMs, latest } from '../ds/series'
import { DEBUG_PATHS } from '../ds/debug'
import { apiFetch } from '../api'
import LlmSpendPanel from '../components/LlmSpendPanel'
import SpendScopeNote from '../components/ds/SpendScopeNote'
import PathSplit, { CoverageTile } from '../components/ds/PathSplit'
import { FiredPanel, PipelineGraphCard } from '../components/PipelineGraphCard'
import TopFixesPanel from '../components/TopFixesPanel'
import { ActionsStrip } from '../components/actions/ActionPanels'
import Collapsible from '../components/ds/Collapsible'
import { modelNames, modelsTitle } from '../ds/runSummary'
import { evaluationTile, observabilityTile } from '../overviewTiles'
import { splitBar } from '../ds/outputSplit'
import { HEURISTIC_NOTE, HALLUCINATION_NOTE } from '../ds/evalHonesty'
import ScopeBar from '../components/ds/ScopeBar'
import ViewLevelSwitcher from '../components/ds/ViewLevelSwitcher'
import LevelChildren from '../components/ds/LevelChildren'
import ScopedOverview from './scoped/ScopedOverview'
import { usePageScope } from '../components/ds/ScopePage'
import { isCounted, PAGE_SCOPE_VIEW } from '../ds/scopePages'
import LoadNotes, { useFailNotes } from '../components/ds/LoadNotes'
import { arr, num, fmtUsd, fmtCost, fmtWhen, fmtDuration, fmtCompressed, fmtCompressedApprox, APPROX_SUFFIX, fmtPct, runTabUrl, fetchJson, errText, RUN_WINDOWS, childCounts, guardTileState, runTitle } from '../runsShared'
import { upFirst, defLabel, defTip } from '../ds/metricDefs'


// Dollar rows of the output split (thinking / acting / answering); none when nothing was split, so old data never reads as $0.00 thinking.
const outputSplitRows = (split) => splitBar(split).map((x) => ({ label: `${x.label} (output, est.)`, value: `${fmtUsd(x.usd)} · ${x.pct}%` }))
const Tile = (props) => <StatTile {...props} />

/* Evaluation / Observability tiles: figures from /api/overview, state and "watch for" line decided by the server (Rust);
   the link goes to where to act. Absent from the response (a failed read, an older server): no tile. */
export function InsightTile({ label, model, testid, trend }) {
  if (!model) return null
  const tip = testid === 'evaluation-tile'
    ? <> <InfoTip label="What the evaluation score measures" testid="evaluation-honesty-tip">{HEURISTIC_NOTE} {HALLUCINATION_NOTE}</InfoTip></>
    : testid === 'observability-tile'
      ? <> <InfoTip label="What ok means" testid="observability-ok-tip">ok = {OK_PCT_NOTE}: a request counts as failed when an AgentQila stage errored (the request itself continued unchanged), not when the provider returned an error. Provider failures are on the Reliability page.</InfoTip></>
      : null
  return (
    <StatTile testid={testid} attrs={{ 'data-state': model.state }} label={<>{label}{tip}</>} value={model.value} tone={model.tone} sub={model.sub}
      trend={trend ? { values: trend.values, higherIsBetter: trend.higherIsBetter } : undefined}
      guide={{ answers: testid === 'evaluation-tile' ? 'Is output quality holding up? (estimate, scored calls only)' : 'Are requests succeeding, and how fast?',
        watch: model.watch, healthy: model.state === 'ok' || model.state === 'needs_data', action: { label: `Open ${model.action}`, to: model.to } }}
      view={{ to: model.to }} />
  )
}

const BUDGET_TONE = { warning: 'text-amber-300', exceeded: 'text-red-300', blocked: 'text-red-300' }
const BUDGET_BAR = { ok: 'bg-emerald-400/70', warning: 'bg-amber-400/80', exceeded: 'bg-red-400/80', blocked: 'bg-red-500/90' }

/* The workspace's budget this month (slice 4 spec 7.3; shared mode only): spent / limit, a % bar, forecast and when the
   period resets, coloured by the server's status (budget.rs); "No budget" without one. */
export function BudgetTile({ ws, refreshKey }) {
  const [{ data, error }] = useLoad(() => wsApi.budget(ws), [ws, refreshKey])
  const status = data && data.status && typeof data.status === 'object' ? data.status : null
  const badge = budgetBadge(status)
  const none = badge.status === 'none'
  const resets = resetsText(data && data.resets_at_s)
  let value = '…'
  let sub = ''
  if (error && !data) { value = '—'; sub = 'Budget unavailable' }
  else if (data && none) { value = 'No budget'; sub = `${money(data.spent_micros, 'micros')} spent this month` }
  else if (data) {
    value = `${money(data.spent_micros, 'micros')} / ${money(data.limit_micros, 'micros')}`
    sub = [`forecast ${money(data.forecast_micros, 'micros')}`, resets].filter(Boolean).join(' · ')
  }
  return (
    <StatTile testid="budget-tile" label={<>Budget · this month</>} badge={!none ? <StatusBadge status={badge.status} label={badge.label} /> : null}
      data-status={badge.status} role="group" aria-label="Budget this month" title={status ? reasonText(status.reason) : undefined}
      value={value} tone={BUDGET_TONE[badge.status] || 'text-white'} sub={sub}
      view={{ to: '/cost/limits', label: none ? 'Set a budget' : 'View budget' }}>
      {!none && (
        <div className="mt-1.5 h-1.5 rounded bg-white/10 overflow-hidden" aria-hidden="true">
          {badge.pct !== null && <div className={`h-full ${BUDGET_BAR[badge.status] || 'bg-gray-500'}`} style={{ width: `${badge.pct}%` }} />}
        </div>
      )}
    </StatTile>
  )
}

// FiredPanel moved to components/PipelineGraphCard.jsx (shared with the scoped pipeline graphs); re-exported for its importers.
export { FiredPanel }

import TrendsSection from '../components/ds/TrendsSection'

/* Overall (as before), or one run, a few runs or one session over their whole life (pages/scoped/ScopedOverview.jsx). */
export default function Overview() {
  const { scope, setScope } = usePageScope('24h')
  if (isCounted(scope)) return <ScopedOverview scope={scope} setScope={setScope} />
  return (
    <div className="space-y-4">
      <ScopeBar scope={scope} setScope={setScope} view={PAGE_SCOPE_VIEW} search rangeNote="The time range of the overall view is set with the buttons below." />
      <OnboardingBanner />
      <OverallOverview />
    </div>
  )
}

function OverallOverview() {
  const debounced = useStore((s) => s.debouncedEventCount)
  const { ws } = useParams()
  const shared = useStore((s) => s.catalogContext && s.catalogContext.mode === 'shared')
  const budgetWs = shared && ws ? ws : null   // a workspace's Overview in shared mode; none in local mode
  const [win, setWin] = useState('24h')
  const [selected, setSelected] = useState(null)
  const [fired, setFired] = useState(null) // { key, data } | { key, error }
  const [guardSummary, setGuardSummary] = useState(null)
  const [guardRestart, setGuardRestart] = useState(null)
  const [guardErr, setGuardErr] = useState({ summary: '', restart: '' })
  const [readNotes, fail] = useFailNotes()  // reads that leave their signal out: said, not shown as empty
  const [alerts, setAlerts] = useState(null)
  const [stuck, setStuck] = useState(null)   // open stuck alerts (GET /api/alerts/stuck); a failed read leaves the signal out
  const wsTo = useWsTo()
  const [hourlyState, setHourly] = useState({ q: '', v: null, note: '' })  // tagged with the clients query it answers
  const [held, setHeld] = useState(null)
  const [srcFail, setSrcFail] = useState({})   // which signal reads failed last time: a failed read is never an all clear
  const [approvals, setApprovals] = useState(null)  // null = not read yet; { denied } = 403 (item omitted); { error } = the read failed (shown as unknown, never as all clear)
  const trendsWin = useRef(null)
  const [trends, setTrends] = useState({})   // spend / latency / evaluation series of the window; a failed read leaves its tile at 'needs data'
  const { search } = useLocation()
  const cq = useMemo(() => clientsParam(clientsFromSearch(search)), [search])
  const hours = (RUN_WINDOWS.find((w) => w.id === win) || RUN_WINDOWS[0]).hours
  // Live events refetch the 7d and 30d windows (seconds of database work each) at most once per 15 s, never while the
  // tab is hidden; the 24h window follows every flush as before.
  const tick = useCoalescedValue(debounced, hours >= HEAVY_HOURS)
  // One `since` per window/refresh, shared by every tile and by the fired lookup (P14).
  const since = useMemo(() => new Date(Date.now() - hours * 3600e3).toISOString(), [hours, tick])

  // Remembered per window (and workspace/scope): a second visit shows the last answer at once, marked "updated N s ago".
  const [ov, reloadOv] = useLoad(() => fetchJson(`/api/overview?since=${encodeURIComponent(since)}`), [since], { swr: `/api/overview?window=${win}` })
  // The origin coverage is its own small read inside /api/overview; the server leaves it null when that read fails (a busy pool, a
  // timeout) and answers the rest. That must not stick until a reload: read the overview again, a few times, a few seconds apart.
  const covTries = useRef(0)
  useEffect(() => { covTries.current = 0 }, [win])   // a new window starts with a fresh retry budget
  useEffect(() => {
    const d = ov.data
    if (!d) return undefined
    if (d.origin_coverage) { covTries.current = 0; return undefined }
    if (covTries.current >= 3) return undefined
    const id = setTimeout(() => { covTries.current += 1; reloadOv() }, 8000)
    return () => clearTimeout(id)
  }, [ov.data]) // eslint-disable-line react-hooks/exhaustive-deps -- reloadOv is stable

  // Guard tile: the week's warnings/blocks (server-cached 15 s) on live events; a failed refresh keeps the last value, marked stale.
  // Pending approvals for the attention list (same endpoint as the Approvals page); a failure becomes an explicit 'unknown' item.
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
  // Restart safety probes the proxy: on a 15 s timer (paused while the tab is hidden, backing off on errors), never per live event.
  usePolling(() => fetchJson(stuckUrl('open')).then((x) => { setStuck((c) => keepIfSame(c, x)); setSrcFail((f) => (f.stuck ? { ...f, stuck: false } : f)) }, (e) => { setStuck(null); setSrcFail((f) => ({ ...f, stuck: true })); throw e }), 30000)
  usePolling(() => fetchJson('/api/guard/restart')
    .then((x) => { setGuardRestart((c) => keepIfSame(c, x)); setGuardErr((e) => ({ ...e, restart: '' })) })
    .catch((e) => { setGuardErr((c) => ({ ...c, restart: errText(e) })); throw e }), 15000)

  // Signals for the Needs-attention list and the cache trend; each read is small and a failure just leaves its signal out.
  useEffect(() => {
    let dead = false
    fetchJson('/api/quality-alerts?limit=20').then((x) => { if (!dead) { setAlerts((c) => keepIfSame(c, Array.isArray(x) ? x : null)); setSrcFail((f) => (f.alerts ? { ...f, alerts: false } : f)) } }).catch((e) => { if (!dead) { fail('quality alerts')(e); setSrcFail((f) => ({ ...f, alerts: true })) } })
    const base = `/api/llm-usage?hours=${Math.min(720, Math.max(1, hours))}`
    const q = cq
    // Same selection as the spend panel. A 503 (older core) falls back to all clients and says so; any other failed
    // filtered read clears the series instead of keeping another selection's.
    readUsage(apiFetch, base, q).then((r) => {
      if (dead) return
      if (!r.ok && !q) { fail('hourly usage')(new Error(r.error || 'request failed')); return }
      setHourly((c) => {
        const series = r.ok && Array.isArray(r.data && r.data.hourly) ? r.data.hourly : null
        const v = usageView({ clientsQ: q, ok: !!series, data: series, prev: c.q === q ? c.v : null })
        const note = r.fellBack ? 'client filter unavailable, showing all clients' : (v.note ? 'could not load for the selected clients' : '')
        return keepIfSame(c, { q, v: v.data, note })
      })
    })
    return () => { dead = true }
  }, [since, cq]) // eslint-disable-line react-hooks/exhaustive-deps -- `hours` changes together with `since`
  useEffect(() => {
    let dead = false
    // Empty the tiles only when the window changed; a live refresh keeps the last series until the new one arrives (no flash).
    if (trendsWin.current !== win) { trendsWin.current = win; setTrends({}) }
    for (const m of ['spend', 'latency', 'evaluation', 'overhead', 'anomalies', 'held']) {
      fetchJson(seriesUrl(m, win)).then((x) => { if (!dead) setTrends((t) => (keepIfSame(t[m], x) === t[m] && m in t ? t : { ...t, [m]: x })) }).catch((e) => { if (!dead) fail(`${m} trend`)(e) })
    }
    return () => { dead = true }
  }, [win, tick])
  useEffect(() => {
    let dead = false
    apiFetch(DEBUG_PATHS.paused).then((r) => (r.ok ? r.json() : null)).then((x) => { if (!dead) { setHeld((c) => keepIfSame(c, Array.isArray(x && x.paused) ? x.paused : null)); setSrcFail((f) => { const bad = !Array.isArray(x && x.paused); return f.held === bad ? f : { ...f, held: bad } }) } }).catch((e) => { if (!dead) { fail('held requests')(e); setSrcFail((f) => ({ ...f, held: true })) } })
    return () => { dead = true }
  }, [debounced])

  const firedKey = selected ? `${selected}|${win}` : ''
  useEffect(() => {
    if (!selected) return undefined
    let dead = false
    fetchJson(`/api/trace/fired?component=${encodeURIComponent(selected)}&since=${encodeURIComponent(since)}`)
      .then((x) => { if (!dead) setFired({ key: firedKey, data: x }) })
      .catch((e) => { if (!dead) setFired({ key: firedKey, error: errText(e) }) })
    return () => { dead = true }
  }, [selected, since]) // eslint-disable-line react-hooks/exhaustive-deps -- firedKey derives from both

  const data = ov.data   // useLoad hands back only this window's answer, never the previous window's numbers as this one's
  const err = ov.data ? null : (ov.error || null)
  const loading = !data && !err
  const g = (data && data.graph) || {}
  const un = (data && data.unattributed) || {}
  const spend = (data && data.spend) || {}
  const cache = (data && data.cache) || {}
  const comp = (data && data.compression) || {}
  const runs = (data && data.runs) || {}
  const safety = (data && data.safety) || {}
  const fire = fired && fired.key === firedKey ? fired : null
  const hourly = hourlyState.q === cq ? hourlyState.v : null  // another selection's series is never shown under this one
  const cacheSeries = useMemo(() => cacheHitSeries(hourly), [hourly])
  const attention = useMemo(() => [...stuckAttention(stuck, wsTo), ...overviewAttention({ data, guardSummary, alerts, held, approvals, scope: ws || 'default', window: win })], [data, guardSummary, alerts, held, approvals, ws, win, stuck]) // eslint-disable-line react-hooks/exhaustive-deps
  // The reads behind the list: a failed or missing one means the page cannot say 'No action needed'.
  const attnSources = useMemo(() => attentionSources({ data, dataError: err, approvals, guardSummary, guardError: guardErr.summary, alerts, held, stuck, failed: srcFail }), [data, err, approvals, guardSummary, guardErr.summary, alerts, held, stuck, srcFail])
  const allRead = mayClaimAllClear(attnSources)
  // A control FAILURE (pipeline errors) is the unhealthy signal; a block that Guard enforced is the rules working.
  const controlOk = !num(safety.errors)
  const empty = data && !num(runs.count) && !num(spend.requests) && !num(g.requests) && !num(un.llm_calls)

  return (
    <div className="cc-overview space-y-4">
      <LoadNotes notes={readNotes} />
      <ViewLevelSwitcher page="overview" />
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Overview</h1>} actions={
        <div className="flex gap-1" role="group" aria-label="Time range">
          {RUN_WINDOWS.map((w) => (
            <button key={w.id} onClick={() => setWin(w.id)} aria-pressed={win === w.id}
              className={`px-2 py-1 text-xs font-mono rounded ${win === w.id ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'}`}>{w.label}</button>
          ))}
        </div>
      }>
        <div>
          <div className="cc-text-meta text-gray-500 font-mono"><span>Across all runs</span>{shared ? ' in this workspace' : ''} <InfoTip label="What this page shows">Spend, cache health, costliest runs and what AgentQila did, across all runs.</InfoTip></div>
          <UpdatedAgo loads={[ov]} />
          <SpendScopeNote className="cc-text-meta text-gray-400" />
          {asOfText(data) && <span data-testid="as-of" className="cc-text-meta font-mono text-gray-500" title="Closed hours come from an hourly rollup; the open hours are read live.">{asOfText(data)} <InfoTip label="About the as-of time">Closed hours come from an hourly rollup; the open hours are read live.</InfoTip></span>}
        </div>
      </PageFrame>
      <ActionsStrip refreshKey={tick} />
      {data ? <LevelChildren data={data} /> : null}
      <Guide answers="How is the whole system doing today?" watch="cost or errors above yesterday" healthy={allRead && controlOk && !attention.some(a => a.severity === 'high')} action={{ label: 'Open Runs', to: '/runs' }} />
      <PlatformStrip />
      {data ? <NeedsAttention items={attention} sources={attnSources} /> : null}
      {data ? <section aria-label="Operational outcomes" className="grid grid-cols-2 xl:grid-cols-4 gap-3" data-testid="overview-outcomes">
        {[['Spend in window', fmtCost(spend.cost, spend.approximate), '/cost'],
          ['Runs in window', num(runs.count).toLocaleString(), '/runs'],
          ['Pipeline errors', num(safety.errors).toLocaleString(), '/guard'],
          ['Decisions and findings', attention.length.toLocaleString(), '#needs-attention-panel']].map(([label, value, to]) =>
          <Link key={label} to={to} className="glass-card p-4 hover:border-cyan-400/40"><span className="block cc-text-meta text-gray-300">{label}</span><strong className="block text-2xl tabular-nums text-white">{value}</strong></Link>)}
      </section> : null}
      {/* running-now-v3: the Quiet runs strip comes from the same rows as Running now; the server's open-span read only when estimates are off */}
      <RunningNowSection quietFallback={data ? <StaleAgents variant="count" /> : null} />
      {err ? <div className="text-xs text-red-400 font-mono">Could not load the overview: {err}</div> : null}
      {loading ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading overview…</div> : null}
      {empty ? (
        <div className="glass-card p-4 text-xs text-gray-400 font-mono">
          Nothing recorded in this window yet. Send traffic through the AgentQila proxy and runs will appear here and under <Link to="/runs" className="text-cyan-300 hover:underline">Runs</Link>.
        </div>
      ) : null}
      <details className="glass-card p-3" data-testid="overview-metric-details"><summary className="cc-text-body text-gray-200 cursor-pointer">Detailed cost, cache, safety and coverage metrics</summary>
      {data || budgetWs ? (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-5 gap-3 items-stretch" data-testid="overview-tiles">
          {/* The Budget tile has its own read: it shows while the overview loads, or when it fails. */}
          {budgetWs ? <BudgetTile ws={budgetWs} refreshKey={debounced} /> : null}
          {data ? <>
          <Tile label="Spend · in window" badge={<TrustBadge trust={data.trust && data.trust.cost} />} value={fmtCost(spend.cost, spend.approximate)}
            view={{ to: '/cost', label: 'View spend' }} breakdown={[{ label: 'In runs', value: fmtUsd(spend.in_runs_usd), to: '/runs?sort=cost' }, { label: 'Unattributed', value: fmtUsd(spend.unattributed_usd), to: '/runs' }, { label: 'Saved by caching', value: fmtUsd(spend.cache_savings) }, ...outputSplitRows(spend.output_split), ...(!budgetWs ? [{ label: 'Share of monthly budget', node: <NoData id="overview.budget-share" compact reason="no monthly budget set" />, note: 'no monthly budget set' }] : [])]}
            sub={`${num(spend.requests).toLocaleString('en-US')} LLM calls · ${PRICE_NOTE}${spend.approximate ? ' · ≈ includes calls before 2026-10-11 (1-hour writes priced as 5-minute)' : ''}`} guide={{ answers: 'What did LLM calls cost in this window?', watch: 'a jump with no matching traffic', action: { label: 'Open costliest runs', to: '/runs?sort=cost' } }} trend={{ values: sparkValues(trends.spend), higherIsBetter: false }}>
          </Tile>
          <Tile label="Cache hit rate" value={`${Math.round(num(cache.hit_rate) * 100)}%`} sub={`${num(cache.misses)} misses${hourlyState.q === cq && hourlyState.note ? ` · ${hourlyState.note}` : ''}`} breakdown={[{ label: 'Cost of misses', value: fmtUsd(cache.miss_cost_usd), to: '/runs?sort=cost' }]} view={{ to: '/runs?sort=cost', label: 'View runs' }} tone={num(cache.misses) ? 'text-amber-300' : 'text-white'} guide={{ answers: 'How much input came from the prompt cache?', watch: 'misses: each one re-pays the prefix', healthy: !num(cache.misses), action: { label: 'See runs with misses', to: '/runs?sort=cost' } }} trend={{ values: cacheSeries, higherIsBetter: true }} />
          <Tile label="Compression" badge={<TrustBadge trust={data.trust && data.trust.savings} />} value={`${fmtCompressedApprox(comp.tokens_saved, comp.approx_requests)} tok`}
            sub={`est. ${fmtUsd(comp.usd_saved)} saved · ${fmtPct(comp.pct_of_input)} of input${num(comp.tokens_added) ? ` · +${fmtCompressed(comp.tokens_added)} grew` : ''}${num(comp.approx_requests) ? ` ${APPROX_SUFFIX}` : ''}${scopeNote(comp.scope) ? ` · ${scopeNote(comp.scope)}` : ''}`}
            tone={num(comp.tokens_saved) ? 'text-emerald-300' : 'text-white'} view={{ to: '/cost', label: 'View savings' }} guide={{ answers: 'Tokens removed before the model saw them (estimate)', watch: num(comp.tokens_added) ? 'tokens added instead of saved' : undefined, healthy: !num(comp.tokens_added), action: { label: 'Open Runs', to: '/runs' } }} />
          <Tile label={upFirst(defLabel(data, "runs", "Runs"))} title={defTip(data, "runs")} value={num(runs.count)} view={{ to: '/runs', label: 'View runs' }} sub={`${num(safety.failed_runs)} failed · ${num(runs.subagents)} subagent runs${num(runs.side_calls) ? ` · ${num(runs.side_calls)} side calls` : ''} · ${num(runs.requests)} LLM calls in window${runs.sent_requests != null ? ` · ${num(runs.sent_requests).toLocaleString('en-US')} sent to a provider${scopeNote(runs.sent_scope) ? ` (${scopeNote(runs.sent_scope)})` : ''}` : ''}`} guide={{ answers: 'How many agent runs happened?', watch: 'an unexpected drop or spike', action: { label: 'Open Runs', to: '/runs' } }} />
          <Tile label="Safety" title={defTip(data, "blocked")} value={num(safety.warned) + num(safety.blocked)} view={{ to: '/guard', label: 'View in Safety' }} sub={`${num(safety.blocked)} blocked (all agents) · ${num(safety.errors)} errors · ${safetyNote(safety.scope)}`} tone={num(safety.errors) ? 'text-red-300' : 'text-white'} guide={{ answers: 'Did guardrails warn or block anything?', watch: 'pipeline errors (a block is the rules working)', healthy: controlOk, action: { label: 'Review in Safety', to: '/guard' } }} />
          <Link to="/guard" className="block hover:ring-1 hover:ring-cyan-500/30 rounded-xl" aria-label="Guard">
            <Tile label="Guard" {...guardTileState(guardSummary, guardErr.summary, guardRestart, guardErr.restart)}
              guide={{ answers: 'Warnings and blocks this week, and whether a restart is safe', watch: 'warnings; a block is the rules working', healthy: !!guardSummary && !guardErr.summary && !num(guardSummary.warnings), action: { label: 'Open Safety', to: '/guard' } }} />
          </Link>
          <InsightTile label="Evaluation" model={evaluationTile(data.evaluation)} testid="evaluation-tile" trend={{ values: sparkValues(trends.evaluation), higherIsBetter: true }} />
          <InsightTile label="Observability" model={observabilityTile(data.observability)} testid="observability-tile" trend={{ values: sparkValues(trends.latency, 'p95'), higherIsBetter: false }} />
          <Tile label="Unattributed" value={num(un.llm_calls)} view={{ to: '/runs', label: 'View runs' }} breakdown={[{ label: 'Cost', value: fmtUsd(un.cost_usd) }]} sub={`${num(un.traced_requests)} traced requests without a run`} guide={{ answers: 'Calls that belong to no run', watch: 'a growing share of spend', healthy: !num(un.llm_calls), action: { label: 'Open Runs', to: '/runs' } }} />
          <CoverageTile coverage={data.origin_coverage} />
          </> : null}
        </div>
      ) : null}
      </details>
      <PathSplit since={since} refreshKey={tick} />
      <Collapsible nested title="LLM spend" defaultOpen={false} remember
        count={data ? fmtCost(spend.cost, spend.approximate) : undefined}
        status={err && !data ? { text: 'Could not load', tone: 'error' } : !data ? { text: 'Loading…', tone: 'loading' } : null}>
        <LlmSpendPanel refreshKey={tick} windowHours={hours} alsoFiltered={['the cache-hit trend (the Cache hit rate figure is not)']} />
      </Collapsible>
      <TopFixesPanel refreshKey={tick} />
      {data ? (
        <Collapsible nested title="Most expensive runs · lifetime cost" defaultOpen={false} remember count={`${arr(data.top_runs).length} ${arr(data.top_runs).length === 1 ? 'run' : 'runs'}`}>
        <div className="glass-card p-3 overflow-x-auto">
          <Guide answers="Which runs were expensive or noisy?" watch="more than 100 warnings in one run" healthy={!arr(data.top_runs).some(r => num(r.total_cache_misses) > 100)} action={{ label: 'Open the noisiest run', to: '/runs?sort=cost' }} />
          <div className="flex items-center justify-between mb-2">
            <h3 className="text-sm font-bold text-white" title="Run cost is lifetime (every call of the run and its subagents); a run that started before the window costs more than its share of the Spend tile">Most expensive runs · lifetime cost <InfoTip label="About lifetime run cost">Run cost is lifetime (every call of the run and its subagents); a run that started before the window costs more than its share of the Spend tile.</InfoTip></h3>
            <Link to="/runs?sort=cost" className="cc-text-meta font-mono text-cyan-300 hover:underline">All runs</Link>
          </div>
          {!arr(data.top_runs).length ? <div className="text-xs text-gray-500 font-mono">No runs in this window.</div> : (
            <table className="w-full min-w-[44rem] text-xs font-mono tabular-nums">
              <thead>
                <tr className="text-left text-gray-500 cc-text-meta uppercase">
                  <th className="pb-1 pr-3 font-normal">Run</th><th className="pb-1 pr-3 font-normal">Started</th>
                  <th className="pb-1 pr-3 font-normal">Source</th><th className="pb-1 pr-3 font-normal">Models</th>
                  <th className="pb-1 pr-3 font-normal text-right">Duration</th><th className="pb-1 pr-3 font-normal text-right">Subagents</th>
                  <th className="pb-1 pr-3 font-normal text-right">Cost (lifetime)</th><th className="pb-1 font-normal text-right">Cache</th>
                </tr>
              </thead>
              <tbody>
                {arr(data.top_runs).map((r) => (
                  <tr key={r.run_id} className="border-b border-white/5 text-gray-300">
                    <td className="py-1.5 pr-3 max-w-[28rem] truncate"><Link to={runTabUrl(r.run_id)} className="text-cyan-300 hover:underline">{runTitle(r)}</Link></td>
                    <td className="pr-3 whitespace-nowrap">{fmtWhen(r.started_at)}</td>
                    <td className="pr-3 whitespace-nowrap">{r.client || '—'}</td>
                    <td className="pr-3 max-w-[14rem] truncate" title={modelsTitle(r.total_models_used)}>{modelNames(r.total_models_used, r.model) || '—'}</td>
                    <td className="pr-3 text-right">{fmtDuration(r.duration_s)}</td>
                    <td className="pr-3 text-right" title={childCounts(r)}>{num(r.subagents)} sub{num(r.side_calls) ? ` +${num(r.side_calls)} side` : ''}</td>
                    <td className="pr-3 text-right" title={`in window: ${fmtUsd(r.window_cost_usd)}`}>{fmtCost(r.total_cost_usd, r.total_cost_approximate)}<TrustBadge trust={r.trust && r.trust.cost} compact /></td>
                    <td className={`text-right ${num(r.total_cache_misses) ? 'text-amber-300' : ''}`}>{num(r.total_cache_misses)} misses</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
        </Collapsible>
      ) : null}
      <Collapsible nested title="Trends" defaultOpen={false} remember count="4 trends">
        <TrendsSection win={win} trends={trends} onRange={setWin} />
      </Collapsible>
      {data ? (
        <Collapsible nested title="Pipeline across runs" defaultOpen={false} remember count={`${num(g.requests).toLocaleString('en-US')} requests`}>
          <PipelineGraphCard nodes={arr(g.nodes)} requests={g.requests} selected={selected}
            onSelect={setSelected} fired={fire} />
        </Collapsible>
      ) : null}
    </div>
  )
}
