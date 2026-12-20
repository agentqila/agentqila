import React, { useEffect, useState } from 'react'
import PageFrame from '../components/ds/PageFrame'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { useStore } from '../store'
import { RUN_TAB_GROUPS, RUN_TAB_VIEWS, resolveRunTab, viewKey, loadTabView, saveTabView, fmtWhen, isUuid, fetchJson, errText, classicUrl, runTitle, originBadge, clientLabel } from '../runsShared'
import { pathBadge } from '../ds/sources'
import RunOverviewTab from '../components/run/RunOverviewTab'
import RunTimelineTab from '../components/run/RunTimelineTab'
import RunHealthTab from '../components/run/RunHealthTab'
import { RunTimeUse } from '../components/TimeUsePanel'
import RunAdvisorTab from '../components/run/RunAdvisorTab'
import { RunNextActions } from '../components/actions/ActionPanels'
import RunAgentsTab from '../components/run/RunAgentsTab'
import RunTraceTab from '../components/run/RunTraceTab'
import ScopedPipelineGraph from '../components/PipelineGraphCard'
import RunQualityTab from '../components/run/RunQualityTab'
import RunSpansTab from '../components/run/RunSpansTab'
import RunWarningsTab from '../components/run/RunWarningsTab'
import RunIncidentsTab from '../components/run/RunIncidentsTab'
import RunCostTab from '../components/run/RunCostTab'
import GuardStrip from '../components/run/GuardStrip'
import RunDebug from '../components/run/RunDebug'
import RunTurnsTab from '../components/run/RunTurnsTab'
import RunHeatTab from '../components/run/RunHeatTab'
import { modelNames, modelsTitle, statusSegments, statusTone } from '../ds/runSummary'
import RunContextTab from '../components/run/RunContextTab'
import RunOverviewExtras from '../components/run/RunOverviewExtras'
import Guide from '../components/ds/Guide'
import { guardRunGuide } from '../ds/runGuides'
import ProvenanceLine from '../components/run/ProvenanceLine'
import Lineage from './Lineage'
import { entityRoute } from '../ds/entityLinks'
import Topology from './Topology'
import { scopeUrl, runScope, sessionScope, topologyUrl } from '../ds/scope'
import EtaChip from '../components/ds/EtaChip'
import { useRunEta } from '../components/ds/useEta'
import { carried, RUN_VIEWS } from '../ds/runViews'
import RunViews from '../components/run/RunViews'
import RunStoryHeader from '../components/run/RunStoryHeader'
import InfoTip from '../components/ds/InfoTip'
import EntityLink from '../components/ds/EntityLink'
import useAncestry from '../components/ds/useAncestry'
import WorkflowVersionLink from '../components/run/WorkflowVersionLink'
import { compareUrl } from '../ds/compareRuns'
import RunSourceNotice from '../components/run/RunSourceNotice'
import RunStructureCard from '../components/run/RunStructureCard'
import RunViewSwitch from '../components/run/RunViewSwitch'
import { structureLine } from '../ds/runSource'
import ObservedOnlyBadge from '../components/ds/ObservedOnlyBadge'

const TONE_DOT = { neutral: 'bg-gray-400', amber: 'bg-amber-400', red: 'bg-red-500' }
const TONE_WORD = { neutral: 'No warnings', amber: 'Warnings', red: 'Blocked or stopped' }

export default function RunPage() {
  const { runId } = useParams()
  const [params, setParams] = useSearchParams()
  // Old ?tab= values (timeline, spans, topology) resolve to a merged tab plus the view they implied; `key` is the pre-merge id that
  // still names the per-view texts (story, source notice).
  const { tab, view } = resolveRunTab(params.get('tab'), params.get('view'))
  const key = viewKey(tab, view)
  const debounced = useStore((s) => s.debouncedEventCount)
  const valid = isUuid(runId)
  // Keyed by run id so a response for a previous run is never shown for this one.
  const [detail, setDetail] = useState({ runId: null, data: null, error: null })
  const [guard, setGuard] = useState({ runId: null, data: null })
  const [handoffs, setHandoffs] = useState({ runId: null, data: null, error: null })

  useEffect(() => {
    if (!valid) return
    let dead = false
    fetchJson(`/api/runs/${runId}`)
      .then((d) => { if (!dead) setDetail({ runId, data: d, error: null }) })
      // A failed live refresh keeps the data already shown and reports the error next to it.
      .catch((e) => { if (!dead) setDetail((cur) => ({ runId, data: cur.runId === runId ? cur.data : null, error: errText(e) })) })
    return () => { dead = true }
  }, [runId, valid, debounced])

  // P13: the handoffs payload (transcript report + handoff notes) is fetched once per run, only when a tab
  // that uses it is opened, and shared by the Turns > Events, Agents > List and Trace > Requests views.
  const needHandoffs = valid && (key === 'timeline' || key === 'agents' || key === 'trace')
  const haveHandoffs = handoffs.runId === runId
  useEffect(() => {
    if (!needHandoffs || haveHandoffs) return
    let dead = false
    fetchJson(`/api/runs/${runId}/handoffs`)
      .then((d) => { if (!dead) setHandoffs({ runId, data: d, error: null }) })
      .catch((e) => { if (!dead) setHandoffs({ runId, data: null, error: errText(e) }) })
    return () => { dead = true }
  }, [runId, needHandoffs, haveHandoffs])

  const cur = detail.runId === runId ? detail : { data: null, error: null }
  const data = cur.data
  const error = valid ? cur.error : 'invalid run id'
  const ho = haveHandoffs ? handoffs : { data: null, error: null }
  const kept = carried(params)
  // A tab-bar click opens a merged tab on the view remembered for it (its default the first time); the view is always written to the URL.
  const selectTab = (id) => setParams(new URLSearchParams({ tab: id, ...(RUN_TAB_VIEWS[id] ? { view: loadTabView(id) } : {}), ...kept }))
  const selectView = (v) => {
    saveTabView(tab, v)
    const p = new URLSearchParams(params)
    p.set('tab', tab); p.set('view', v)
    setParams(p)
  }
  const tabViews = RUN_TAB_VIEWS[tab]
  const run = data && data.run
  const g = guard.runId === runId ? guard.data : null
  const tone = statusTone(g)
  const segs = run ? statusSegments(run, g) : []
  const eta = useRunEta(valid ? runId : '')
  const ancestry = useAncestry(run)
  const role = useStore((s) => s.user && s.user.role)
  return (
    <div className="space-y-4">
      <div className="min-w-0">
        <div className="cc-text-label font-mono text-gray-500">
          <Link to="/runs" className="hover:text-cyan-300">Runs</Link>
          {run && run.parent_run_id ? <>{' / '}<EntityLink kind="subagent" id={run.parent_run_id}>parent run</EntityLink></> : null}
          {' · '}<Link to={classicUrl(data && data.classic_span_id)} className="hover:text-cyan-300" title="The classic Agent Run page, on this run's first legacy run span">Classic view</Link>
        </div>
        <PageFrame heading={<h1 className="text-lg font-bold text-white truncate" title={run ? runTitle(run) : ''}>{run ? runTitle(run) : 'Run'}</h1>}
          chips={<InfoTip label="About runs and Session IDs" testid="run-terms-tip">A run is one agent's work. Subagents it started are listed under it. Session ID is the client's label shared by the run and its subagents.</InfoTip>} />
        {run ? (
          <div className="text-xs text-gray-400 mt-1 flex flex-wrap items-center gap-x-2 gap-y-1">
            {run.privacy_mode ? <span className="px-1.5 rounded border border-white/15 text-gray-300 cc-text-label font-mono" data-testid="run-privacy-mode"
              title="The content privacy mode this run ran under. A stricter mode applies to new content only.">Content: {run.privacy_mode}</span> : null}
            <span className={`px-1.5 rounded cc-text-label font-semibold ${pathBadge(run).muted ? 'text-gray-500 italic' : 'bg-white/10 text-gray-200'}`} title={pathBadge(run).title} data-testid="run-path" data-path={pathBadge(run).id}>{pathBadge(run).label}</span>
            <ObservedOnlyBadge of={run} />
            {originBadge(run) ? <span className={`px-1.5 rounded cc-text-label font-semibold ${originBadge(run).muted ? 'text-gray-500 italic' : 'bg-white/10 text-gray-200'}`}>{originBadge(run).label}{originBadge(run).sender ? `: ${originBadge(run).sender}` : ''}</span> : null}
            <span>{fmtWhen(run.started_at)}</span><span aria-hidden="true">·</span>
            <span>{clientLabel(run)}</span><span aria-hidden="true">·</span>
            <span title={modelsTitle(run.total_models_used)}>{modelNames(run.total_models_used, run.model) || '?'}</span>
            {run.cwd ? <><span aria-hidden="true">·</span><span className="font-mono cc-text-label truncate max-w-full" title={run.cwd}>{run.cwd}</span></> : null}
          </div>
        ) : null}
        {run ? (
          <div className="flex flex-wrap items-center gap-2 mt-3 text-sm text-gray-200" data-testid="run-status">
            <span aria-hidden="true" className={`inline-block w-2.5 h-2.5 rounded-full shrink-0 ${TONE_DOT[tone]}`} />
            <span className="sr-only">{TONE_WORD[tone]}</span>
            <span>{segs.map((x, i) => (x.strong ? <strong key={i} className="text-white">{x.text}</strong> : <React.Fragment key={i}>{x.text}</React.Fragment>))}</span>
            <RunDebug key={runId} run={run} familyIds={(data.children || []).map((c) => c.run_id)} />
            <Link to={`/runs/${runId}/replay`} className="cc-text-label font-mono text-cyan-300 hover:underline" data-testid="replay-link">Replay with another model →</Link>
            <Link to={`/runs/${runId}?tab=trace`} className="cc-text-label font-mono text-cyan-300 hover:underline">Execution graph →</Link>
            <Link to={topologyUrl(runScope(runId))} className="cc-text-label font-mono text-cyan-300 hover:underline" data-testid="topology-link">Open topology for this run →</Link>
            <Link to={scopeUrl('/cost/savings', runScope(runId))} className="cc-text-label font-mono text-cyan-300 hover:underline" data-testid="compression-link">Compression for this run →</Link>
            {run && run.session_id ? <Link to={scopeUrl('/cost/savings', sessionScope(run.session_id))} className="cc-text-label font-mono text-cyan-300 hover:underline" data-testid="compression-session-link">Compression for all runs with this Session ID →</Link> : null}
            <Link to={`/runs/${runId}?tab=lineage`} className="cc-text-label font-mono text-cyan-300 hover:underline" data-testid="lineage-link">Lineage →</Link>
            <Link to={`/runs/${runId}/provenance`} className="cc-text-label font-mono text-cyan-300 hover:underline">Provenance →</Link>
            <Link to={compareUrl('/runs', runId, '')} className="cc-text-label font-mono text-cyan-300 hover:underline" data-testid="compare-with-link" title="Open Compare with this run as A and pick the other run">Compare with… →</Link>
            <Link to={entityRoute('run', runId) + '/execution'} className="cc-text-meta font-mono text-cyan-300 hover:underline" data-testid="execution-link">Execution tree →</Link>
            <WorkflowVersionLink key={`wf-${runId}`} runId={runId} />
          </div>
        ) : null}
        {run && structureLine(data && data.execution_summary) ? (
          <div className="cc-text-label font-mono text-gray-400 mt-2" data-testid="run-structure-line">
            Structure: {structureLine(data.execution_summary)} · <Link to={entityRoute('run', runId) + '/execution'} className="text-cyan-300 hover:underline">Execution tree</Link>
          </div>
        ) : null}
        {run && eta ? <EtaChip key={runId} est={eta} variant="line" className="mt-2" /> : null}
      </div>
      {valid ? <RunStoryHeader runId={runId} data={data} tab={key} runs={ancestry} canWrite={role !== 'viewer'} /> : null}
      {valid ? <ProvenanceLine key={`p-${runId}`} runId={runId} /> : null}
      {valid ? <GuardStrip key={runId} runId={runId} run={run} familyIds={data ? (data.children || []).map((c) => c.run_id) : []} onData={(d) => setGuard({ runId, data: d })} /> : null}
      {g ? <Guide {...guardRunGuide(g, runId)} /> : null}
      {valid ? <RunViews runId={runId} tab={tab} view={view} classicSpanId={(data && data.classic_span_id) || ''} requestId={params.get('request') || ''} keep={kept} /> : null}
      <div className="flex items-end gap-1 border-b border-white/5 overflow-x-auto overflow-y-hidden" role="tablist" aria-label="Sections of this run" data-testid="run-tabbar">
        {RUN_TAB_GROUPS.map((g, gi) => (
          <div key={g.id} role="presentation" data-testid={`run-tabgroup-${g.id}`} className={`flex flex-col shrink-0 ${gi ? 'ml-2 pl-2 border-l border-white/15' : ''}`}>
            <span aria-hidden="true" className="px-3 cc-text-label uppercase tracking-wider text-gray-500 font-mono">{g.label}</span>
            <div className="flex gap-1">
              {g.tabs.map(([id, label]) => (
                <button key={id} role="tab" aria-selected={tab === id} onClick={() => selectTab(id)} title={(RUN_VIEWS.find((v) => v.tab === id) || {}).question || undefined}
                  className={`px-3 py-2 text-xs font-mono -mb-px border-b-2 whitespace-nowrap ${tab === id ? 'border-cyan-400 text-cyan-300' : 'border-transparent text-gray-400 hover:text-white'}`}>
                  {label}
                </button>
              ))}
            </div>
          </div>
        ))}
      </div>
      {error ? <div className="text-xs text-red-400 font-mono">{data ? `Refresh failed: ${error}` : error}</div> : null}
      {!data && !error ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading run…</div> : null}
      {tabViews ? <RunViewSwitch views={tabViews.views} view={view} onChange={selectView} label={`${(RUN_TAB_GROUPS.flatMap((g) => g.tabs).find(([id]) => id === tab) || [])[1]} views`} /> : null}
      {data ? <RunSourceNotice src={data.run_source} tab={key} /> : null}
      {data && tab === 'overview' ? <RunOverviewTab data={data} /> : null}
      {data && tab === 'overview' ? <RunStructureCard summary={data.execution_summary} to={entityRoute('run', runId) + '/execution'} /> : null}
      {data && tab === 'overview' ? <RunOverviewExtras key={runId} runId={runId} /> : null}
      {data && tab === 'overview' ? <ScopedPipelineGraph key={`pipeline-${runId}`} kind="run" spec={{ base: '/api/scope/pipeline', params: { run: runId } }} /> : null}
      {data && key === 'timeline' ? <RunTimelineTab key={runId} runId={runId} handoffs={ho.data} handoffsError={ho.error}
        approxRequests={data.run ? data.run.total_compression_approx_requests : 0} /> : null}
      {data && key === 'turns' ? <RunTurnsTab key={runId} runId={runId} /> : null}
      {data && tab === 'heatmap' ? <RunHeatTab key={runId} runId={runId} /> : null}
      {data && tab === 'health' ? <RunHealthTab key={runId} runId={runId} /> : null}
      {data && tab === 'health' ? <RunTimeUse key={`tu-${runId}`} runId={runId} /> : null}
      {data && tab === 'advisor' ? <RunNextActions key={`next-${runId}`} runId={runId} /> : null}
      {data && tab === 'advisor' ? <RunAdvisorTab key={runId} runId={runId} /> : null}
      {data && key === 'agents' ? <RunAgentsTab runId={runId} handoffs={ho.data} error={ho.error}
        onRetry={() => setHandoffs({ runId: null, data: null, error: null })} /> : null}
      {data && key === 'topology' ?<Topology key={runId} runId={runId} embedded /> : null}
      {data && key === 'trace' ? <RunTraceTab key={runId} runId={runId} data={data} handoffs={ho.data} handoffsError={ho.error}
        onRetryHandoffs={() => setHandoffs({ runId: null, data: null, error: null })} /> : null}
      {data && tab === 'context' ? <RunContextTab key={runId} runId={runId} run={data.run} cacheHealth={data.cache_health} /> : null}
      {data && tab === 'lineage' ? <Lineage key={runId} runId={runId} embedded /> : null}
      {data && tab === 'quality' ? <RunQualityTab key={runId} runId={runId} /> : null}
      {data && key === 'spans' ?<RunSpansTab key={runId} runId={runId} score={params.get('score') || ''} /> : null}
      {data && tab === 'warnings' ? <RunWarningsTab key={runId} runId={runId} /> : null}
      {data && tab === 'incidents' ? <RunIncidentsTab key={runId} runId={runId} /> : null}
      {data && tab === 'cost' ? <RunCostTab key={runId} runId={runId} data={data} /> : null}
    </div>
  )
}
