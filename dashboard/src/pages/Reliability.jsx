import React, { useMemo } from 'react'
import PageFrame from '../components/ds/PageFrame'
import { useSearchParams } from 'react-router-dom'
import useLoad from '../components/ds/useLoad'
import UpdatedAgo from '../components/ds/UpdatedAgo'
import StatTile from '../components/ds/StatTile'
import Guide from '../components/ds/Guide'
import InfoTip from '../components/ds/InfoTip'
import ScopeBar from '../components/ds/ScopeBar'
import RunsBehind from '../components/ds/RunsBehind'
import { TrendChart } from '../components/ds/Trend'
import { NoData, NoCell, Pill, Section, DisabledAction, TH, TD, useIsAdmin, MANAGE_REASON } from '../components/ds/Wf'
import { fetchJson } from '../runsShared'
import { seriesUrl, sparkValues, chartPoints, spanHours, fmtMs } from '../ds/series'
import { reliabilityModel, latencyWords, OK_DEFINITION } from '../ds/reliabilityView'
import { withScope } from '../ds/scope'
import LoadNotes from '../components/ds/LoadNotes'
import { ANALYTIC_VIEW, pageScope, scopedUrl, isCounted, scopeMiss, scopedWhat } from '../ds/scopeBehind'
import StoryTip from '../components/ds/StoryTip'
import { reliabilityStory } from '../ds/tabStories'

export default function Reliability() {
  const [params, setParams] = useSearchParams()
  const scope = useMemo(() => pageScope(params, '24h'), [params])
  const setScope = sc => { const p = withScope(params, sc); p.delete('window'); setParams(p) }
  const range = scope.range
  const counted = isCounted(scope)
  const key = params.toString()
  // A run / runs / session reads its whole life (the server ignores the range); overall reads are unchanged.
  const [rel] = useLoad(() => fetchJson(scopedUrl(`/api/reliability?range=${range}`, scope)), [range, key], { swr: scopedUrl(`/api/reliability?range=${range}`, scope) })
  const [lat] = useLoad(() => fetchJson(scopedUrl(seriesUrl('latency', range), scope)), [range, key], { soft: null, swr: scopedUrl(seriesUrl('latency', range), scope) })
  const [err] = useLoad(() => fetchJson(scopedUrl(seriesUrl('errors', range), scope)), [range, key], { soft: null, swr: scopedUrl(seriesUrl('errors', range), scope) })
  const m = useMemo(() => reliabilityModel(rel.data), [rel.data])
  const isAdmin = useIsAdmin()
  const manageWhy = isAdmin ? 'Edit via cc.config.json until config API lands' : MANAGE_REASON
  const words = latencyWords(lat.data && lat.data.points)
  const where = counted ? 'for these runs' : 'in this range'
  return (
    <div className="space-y-4">
      <LoadNotes loads={[['latency trend', lat], ['error trend', err]]} />
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Reliability</h1>} chips={<StoryTip story={reliabilityStory(rel.data)} testid="reliability-story" />}>
        <div>
          <UpdatedAgo loads={[rel, lat, err]} />
          <div className="cc-text-label text-gray-500 font-mono">Model path health <InfoTip label="What this page shows">Is the path to the model working? Provider problems and AgentQila's own overhead are kept apart.</InfoTip></div>
        </div>
      </PageFrame>
      <ScopeBar scope={scope} setScope={setScope} view={ANALYTIC_VIEW} sessionName={scope.kind === 'session' ? scope.sessionId.slice(0, 8) : undefined}
        note={counted ? 'Every figure on this page is summed from the requests these runs recorded; a subagent run is counted with its parent.' : 'This is an overall total: it adds up every run in the range. Pick a run or Session ID to see where the figures come from.'} />
      {rel.error ? <div className="text-xs text-red-400 font-mono" data-testid="rel-error">{counted ? scopeMiss(scope.kind, rel.error, 'reliability') : `Could not load reliability: ${rel.error}`}</div> : null}
      {!m && !rel.error ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading reliability…</div> : !m ? null : (
        <>
          <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
            <StatTile label="Requests ok" testid="rel-ok" badge={<Pill tone={m.empty ? 'plain' : m.errorPct > 2 ? 'warn' : 'ok'}>{m.empty ? 'No data' : m.errorPct > 2 ? 'Watch' : 'Healthy'}</Pill>} value={m.okPct === null ? 'needs data' : `${m.okPct}%`} tone={m.okPct === null ? 'text-gray-400' : m.failed ? 'text-amber-300' : 'text-white'}
              sub={m.empty ? `no forwarded requests ${where}` : `${m.requests.toLocaleString('en-US')} forwarded · ${m.failed.toLocaleString('en-US')} failed`}
              trend={{ values: sparkValues(err.data).map(v => 100 - v), higherIsBetter: true }}
              guide={{ answers: OK_DEFINITION, watch: m.watch, healthy: m.healthy || m.empty, action: { label: 'Open failing requests', to: '/traces' } }} />
            <StatTile label="Rate limited (429)" testid="rel-429" badge={<Pill tone={m.rateLimited ? 'warn' : 'ok'}>{m.rateLimited ? 'Watch' : 'None'}</Pill>} value={m.empty ? 'needs data' : m.rateLimited} tone={m.rateLimited ? 'text-amber-300' : 'text-white'} sub="provider said slow down"
              guide={{ answers: 'Is the provider throttling you?', watch: 'any 429', healthy: !m.rateLimited, action: { label: 'Open failing requests', to: '/traces' } }} />
            <StatTile label="Provider errors / unreachable" testid="rel-5xx" badge={<Pill tone={m.serverErrors || m.unreachable ? 'bad' : 'ok'}>{m.serverErrors || m.unreachable ? 'Failing' : 'None'}</Pill>} value={m.empty ? 'needs data' : `${m.serverErrors} / ${m.unreachable}`} tone={m.serverErrors || m.unreachable ? 'text-red-300' : 'text-white'}
              sub={`${m.clientErrors} refused (4xx) · retries ${m.retries} · timeouts ${m.timeouts}`}
              guide={{ answers: 'Did the provider fail or refuse requests?', watch: 'any 5xx or unreachable', healthy: !m.serverErrors && !m.unreachable, action: { label: 'Open failing requests', to: '/traces' } }} />
            <StatTile label="Latency p95" testid="rel-latency" badge={<Pill>{words ? 'Recorded' : 'No data'}</Pill>} value={words ? fmtMs(words.p95) : 'needs data'} sub={words ? `p50 ${fmtMs(words.p50)} · p99 ${fmtMs(words.p99)} (latest ${range === '30d' ? 'day' : 'hour'})` : `no latency recorded ${where}`}
              trend={{ values: sparkValues(lat.data, 'p95'), higherIsBetter: false }}
              guide={{ answers: 'How long a call takes from arrival to the reply\'s usage', watch: 'p95 rising with steady traffic', healthy: !words, action: { label: 'Open Runs', to: '/runs' } }} />
          </div>

          <Section title="Availability SLO and error budget" testid="rel-slo"
            guide={{ answers: 'How much of the monthly error budget is gone?', watch: 'burn rate above 1.0x, or budget over 80% used', allowed: false, denyReason: manageWhy, action: { label: 'Page on-call', to: '/guard/alerts' } }}>
            <div className="text-xs font-mono text-gray-300">Actual {where}: {m.okPct === null ? 'no forwarded requests' : `${m.okPct}% of requests succeeded`}. Target (SLO): <NoCell id="rel.slo" label="not configured" /></div>
            <div className="h-2 rounded bg-white/5 relative" role="img" aria-label="Error budget used: no target, so no bar"><span className="absolute left-[80%] top-[-2px] bottom-[-2px] w-px bg-white/60" aria-hidden="true" /></div>
            <div className="text-[10px] font-mono text-gray-600">Error budget bar <InfoTip label="How to read the error budget bar">The white tick marks the 80% line of the budget. Error budget used and burn rate need a target.</InfoTip></div>
            <NoData id="rel.slo" />
          </Section>

          <div className="glass-card p-4" data-testid="rel-error-chart">
            <h3 className="text-sm font-bold text-white mb-1">Error rate</h3>
            <TrendChart points={chartPoints(err.data)} range={range} spanHours={spanHours(err.data)} higherIsBetter={false} unit="%" />
            <Guide answers="Where do requests fail?" watch="error rate above 2%, or 429s rising" healthy={m.healthy || m.empty} action={{ label: 'Open failing requests', to: '/traces' }} />
          </div>

          <div className="glass-card p-4" data-testid="rel-latency-chart">
            <h3 className="text-sm font-bold text-white mb-1">Latency</h3>
            <TrendChart points={chartPoints(lat.data)} series="percentiles" range={range} spanHours={spanHours(lat.data)} higherIsBetter={false} unit=" ms" />
            <Guide answers="p50, p95 and p99 of request latency" watch="p99 far above p95" healthy={!words} action={{ label: 'Open Runs', to: '/runs' }} />
          </div>

          <div className="glass-card p-4" data-testid="rel-overhead">
            <h3 className="text-sm font-bold text-white mb-2">Where the time goes</h3>
            {m.overhead ? (
              <div className="text-xs font-mono text-gray-300 space-y-1">
                <div>AgentQila pre-processing: p50 {fmtMs(m.overhead.ccP50)} · p95 {fmtMs(m.overhead.ccP95)}</div>
                <div>Provider time to first byte: p50 {fmtMs(m.overhead.upP50)} · p95 {fmtMs(m.overhead.upP95)}</div>
                <div className="text-gray-500">From {m.overhead.n.toLocaleString('en-US')} requests that recorded timing.</div>
              </div>
            ) : <div className="text-xs text-gray-500 font-mono">needs data: no request {where} recorded timing</div>}
            <Guide answers="Is slowness ours or the provider's?" watch="pre-processing close to the provider's time" healthy={!m.overhead} action={{ label: 'Open Traces', to: '/traces' }} />
          </div>
          <Section title="By provider" testid="rel-providers"
            guide={{ answers: 'Which provider is failing, and is a fallback ready?', watch: 'error rate above 2% with no fallback', allowed: false, denyReason: manageWhy, action: { label: 'Enable fallback', to: '/quality/reliability' } }}>
            <div className="overflow-x-auto"><table className="w-full text-xs font-mono min-w-[36rem]">
              <thead><tr>{['Provider', 'Errors', '429s', 'Retries', 'Fallbacks', 'Timeouts', 'Status'].map(c => <th key={c} className={TH}>{c}</th>)}</tr></thead>
              <tbody><tr className="border-t border-white/5 text-gray-300"><td className={TD}>All providers (not split)</td><td className={TD}>{m.empty ? '—' : m.failed.toLocaleString('en-US')}</td><td className={TD}>{m.empty ? '—' : m.rateLimited}</td><td className={TD}>{m.retries}</td><td className={TD}><NoCell id="rel.provider" /></td><td className={TD}>{m.timeouts}</td><td className={TD}><NoCell id="rel.provider" label="per provider: no data" /></td></tr></tbody>
            </table></div>
            <NoData id="rel.provider" />
            <div className="flex gap-3 items-center flex-wrap"><DisabledAction label="Enable fallback" reason={manageWhy} planned /><NoCell id="rel.fallback" label="Fallback and paging: not available" /></div>
          </Section>

          <Section title="Provider status markers" testid="rel-markers"
            guide={{ answers: "Were slow spells the provider's fault?", watch: 'a marker that matches a latency rise', healthy: true }}>
            <NoData id="rel.markers" />
          </Section>

          <Section title="AgentQila overhead over time" testid="rel-overhead-trend">
            <NoData id="rel.overhead_trend" />
          </Section>

          <Section title="Reliability incidents" testid="rel-incidents"
            guide={{ answers: 'What went wrong lately and how long did it last?', watch: 'the same cause twice in a month', action: { label: 'Open incident', to: '/quality/reliability' }, allowed: false, denyReason: 'No incident records exist' }}>
            <NoData id="rel.incidents" />
          </Section>
          {counted ? <RunsBehind scope={scope} metric="reliability" testid="rel-runs-behind" title={`Runs behind these requests (${scopedWhat(scope.kind)})`} /> : null}
          <div className="text-[10px] font-mono text-gray-600">What ok means <InfoTip label="What counts as ok">{OK_DEFINITION}</InfoTip> Retries and timeouts are not recorded by the proxy. No availability target (SLO) is configured, so no error-budget burn is shown.</div>
        </>
      )}
    </div>
  )
}
