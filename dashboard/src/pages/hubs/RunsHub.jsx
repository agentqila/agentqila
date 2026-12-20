import React, { createContext, useContext, useMemo } from 'react'
import FirstRunEmpty from '../../components/ds/FirstRunEmpty'
import { Link, Navigate, useLocation } from 'react-router-dom'
import PageTabs from '../../components/ds/PageTabs'
import RunsStory from '../../components/run/RunsStory'
import { useWsTo } from '../../components/ds/useHubBase'
import { useExcludedMap, isExcluded } from '../../ds/capability'
import useLoad from '../../components/ds/useLoad'
import { fetchJson } from '../../runsShared'
import { tabCapability } from '../../ds/hubTabs'
import { PAGE_WHY } from '../../ds/pageWhy'
import { REFUSED } from '../../ds/hubHeadlines'
import { RUN_WINDOWS } from '../../runsShared'
import { useStore } from '../../store'
import Runs from '../Runs'
import RunsHeatmap from '../RunsHeatmap'
import Topology from '../Topology'
import Lineage from '../Lineage'
import Traces from '../Traces'
import RunsCompare from '../RunsCompare'
import { exploreCardList, exploreAction, latestRunState, otherViewsTarget, CLASSIC_PAGES } from '../../ds/runViews'
import InfoTip from '../../components/ds/InfoTip'

// Runs (plan cluster C5), at /runs: List (the Runs page, default), Heatmap (/runs/heatmap), Topology, Lineage, Traces (/runs/traces, the
// Traces page mounted in place) and Explore (/runs/explore: cards for the views of a run). Old URLs: /topology -> /runs/topology,
// /lineage -> /runs/lineage, /runs/other (the earlier "Other views" tab) -> /runs/explore. Execution Trace, Agent runs, Handoffs and
// Context analytics keep their routes (they redirect to the run's views) and are opened from a run (RunViews strip) and from Explore;
// each classic page is linked from its view. Bodies are the existing pages, unchanged.
//
// The List tab renders the Runs page as is; the stale-runs chip (StaleAgents, testid stale-agents-chip) lives inside the Runs page
// (release-2 removed the empty runs-slot-chips slot so there is exactly one chip).
// query parameters of the Runs list (and the run picker) that mean nothing on the other tabs: dropped when switching tabs; scope keys are kept
const RUNS_ONLY_KEYS = ['window', 'client', 'sort', 'ids', 'run', 'origin', 'path', 'active', 'dir', 'q', 'page', 'a', 'b']

// Explore: one card per page that is not a tab of its own, each stating the question it answers. The views of a run open from the run
// (RunViews strip on /runs/:runId); the cards open them for the newest run, so nothing here is a bare list of links.
// the runs of the last 24 hours, read once by the hub (the headline uses them too) and shared with Explore: no second read
const RunsData = createContext({ data: null, loading: true })

function Explore() {
  const ws = useWsTo()
  const excluded = useExcludedMap()
  const r = useContext(RunsData)
  const latest = latestRunState(r.data, r.loading)
  const cards = exploreCardList(excluded)
  return (
    <div className="space-y-3" data-testid="runs-explore">
      <p className="text-[11px] font-mono text-gray-500 flex items-center gap-2">Other views of a run <InfoTip label="About other views of a run">Pages that look at a run from another side. Open one for the newest root run of the last 24 hours here, or choose a run in the List and use the Views row on its page.
        The old addresses /trace, /agent-run, /handoffs and /context-analytics still work, and the earlier pages stay at /classic/*.</InfoTip></p>
      <ul className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4" aria-label="Views of a run">
        {cards.map((c) => {
          const act = exploreAction(c, latest, ws)
          const why = (c.tab && PAGE_WHY[`/${c.tab}`] && PAGE_WHY[`/${c.tab}`].why) || c.detail
          return (
            <li key={c.id} className="glass-card p-4 flex flex-col gap-2 h-full" data-testid={`runs-explore-${c.id}`}>
              <h2 className="text-sm font-bold text-white">{c.label}</h2>
              <p className="text-xs text-gray-300">{c.question}</p>
              <p className="text-[11px] font-mono text-gray-500 grow">{why}</p>
              <div className="text-xs font-mono">
                {act.href
                  ? <Link to={act.href} className="text-cyan-300 hover:underline" data-testid={`runs-explore-open-${c.id}`}>{act.label} →</Link>
                  : <span className="text-gray-500" data-testid={`runs-explore-open-${c.id}`} role="status">{act.label}: {act.reason}</span>}
                {!c.tab ? <Link to={ws('/runs')} className="ml-3 text-gray-400 hover:text-white" data-testid={`runs-explore-choose-${c.id}`}>Choose a run</Link> : null}
              </div>
            </li>
          )
        })}
      </ul>
      <p className="text-[11px] font-mono text-gray-500" data-testid="runs-explore-classic">Classic versions:{' '}
        {CLASSIC_PAGES.map((c, i) => <React.Fragment key={c.to}>{i ? ' · ' : ''}<Link to={ws(c.to)} className="text-cyan-300 hover:underline">{c.label}</Link></React.Fragment>)}</p>
      {cards.length === 0 ? <div className="text-xs text-gray-500 font-mono" role="status">Every view listed here is excluded by policy.</div> : null}
    </div>
  )
}

const tabs = [
  { id: 'list', label: 'List', element: <Runs />, capability: tabCapability('runs', 'list') },
  { id: 'heatmap', label: 'Heatmap', element: <RunsHeatmap />, capability: tabCapability('runs', 'heatmap'), orgWide: true },
  { id: 'topology', label: 'Topology', element: <Topology />, capability: tabCapability('runs', 'topology'), orgWide: true },
  { id: 'lineage', label: 'Lineage', element: <Lineage />, capability: tabCapability('runs', 'lineage'), orgWide: true },
  { id: 'traces', label: 'Traces', element: <Traces />, capability: tabCapability('runs', 'traces') },
  { id: 'compare', label: 'Compare', element: <RunsCompare />, capability: tabCapability('runs', 'compare') },
  { id: 'explore', label: 'Explore', element: <Explore />, capability: tabCapability('runs', 'explore') },
]

// the story strip of the open tab (components/run/RunsStory.jsx, plan 2026-11-08 slice S2)
function Headline({ base, r, runsOn, period }) {
  const excluded = useExcludedMap()
  const { pathname } = useLocation()
  const heatmapOn = !tabCapability('runs', 'heatmap').some(id => isExcluded(excluded, id))
  const rest = pathname.startsWith(base) ? pathname.slice(base.length).replace(/^\/+|\/+$/g, '') : ''
  const tab = tabs.some((t) => t.id === rest) ? rest : 'list'
  return <RunsStory tab={tab} r={r} runsOn={runsOn} base={base} heatmapOn={heatmapOn} period={period} />
}

export default function RunsHub() {
  const ws = useWsTo()
  const loc = useLocation()
  const base = ws('/runs')
  const params = new URLSearchParams(loc.search)
  const window = RUN_WINDOWS.find(w => w.id === params.get('window')) || RUN_WINDOWS.find(w => w.id === '7d')
  const period = window.hours === 24 ? '24 hours' : `${window.hours / 24} days`
  const client = params.get('client') || ''
  const origin = params.get('origin') || ''
  const path = params.get('path') || ''
  const search = (params.get('q') || '').slice(0, 64)
  const tick = useStore(s => s.debouncedEventCount)
  const epoch = useStore(s => s.scopeEpoch)
  const since = useMemo(() => new Date(Date.now() - window.hours * 3600e3).toISOString(), [window.hours])
  const query = new URLSearchParams({ since, limit: '500' })
  if (client) query.set('client', client)
  if (origin) query.set('origin', origin)
  if (path) query.set('path', path)
  if (search) query.set('q', search)
  const excluded = useExcludedMap()
  const runsOn = !tabCapability('runs', 'list').some(id => isExcluded(excluded, id))
  // no read while ui:runs is excluded; one read feeds the headline and Explore
  const [r] = useLoad(() => (runsOn ? fetchJson(`/api/runs?${query}`).catch(() => REFUSED) : Promise.resolve(null)), [since, runsOn, client, origin, path, search, tick, epoch])
  // the earlier "Other views" tab is now Explore: its address keeps working, with query and hash
  const other = otherViewsTarget(loc.pathname, loc.search, loc.hash, base)
  if (other) return <Navigate to={other} replace />
  return (
    <RunsData.Provider value={r}>
      <PageTabs base={base} tabs={tabs} mode="path" defaultTab="list" dropKeys={RUNS_ONLY_KEYS} testid="runs-hub" heading={<h1 className="text-lg font-bold text-white">Runs</h1>} header={<FirstRunEmpty page="runs"><Headline base={base} r={r} runsOn={runsOn} period={period} /></FirstRunEmpty>} />
    </RunsData.Provider>
  )
}
