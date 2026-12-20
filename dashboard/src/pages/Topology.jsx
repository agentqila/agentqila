import React, { useCallback, useEffect, useMemo, useState } from 'react'
import PageFrame from '../components/ds/PageFrame'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import Guide from '../components/ds/Guide'
import InfoTip from '../components/ds/InfoTip'
import Collapsible from '../components/ds/Collapsible'
import { NoData, NoCell, Section } from '../components/ds/Wf'
import TopologyCanvas from '../components/topology/TopologyCanvas'
import { TopologyToolbar, TopologyLegend, MiniMap, TopologyDetail, TopologyTable } from '../components/topology/TopologyPanels'
import useTopologyData from '../components/topology/useTopologyData'
import ScopeBar from '../components/ds/ScopeBar'
import { RUN_LIST_LIMIT } from './useScopedRuns'
import RunSearch from '../components/topology/RunSearch'
import { parseScope, withScope, isRunScoped, sampleNote, scopeUrl, topologyUrl, overallScope, runScope, DEFAULT_RANGE } from '../ds/scope'
import { buildTopology, selectGraph, clientsOf, runLink } from '../ds/topologyModel'
import EntityLink from '../components/ds/EntityLink'
import { layoutGraph, fitView, zoomAt, centerOn } from '../ds/topologyLayout'

const idsUrl = (ids, win) => `/runs?window=${win}&ids=${ids.slice(0, 50).join(',')}`
const METRIC_IDS = ['cost', 'requests', 'latency', 'errors', 'tokens']
const DEFAULTS = { metric: 'cost', q: '', client: '', minCalls: 0, showTools: true, showMcp: true, onlyLive: false, onlyFlagged: false }

/* Agent topology: main agents per client, subagent types (their runs fold inside, collapsed by default), tools, MCP
   servers and models, with delegation, tool-call and model-use edges. Built from runs, agent trees and tool rows the
   dashboard already reads, lazily. A figure with no source is shown as "No data available", never as 0. */
export default function Topology({ runId = '', embedded = false } = {}) {
  const navigate = useNavigate()
  const [params, setParams] = useSearchParams()
  const scope = useMemo(() => (runId ? runScope(runId) : parseScope(params)), [params, runId])
  const win = scope.range
  const runScoped = isRunScoped(scope)
  // Run first: a bare /topology is the run search and draws nothing. A graph needs a run (or runs), an agent, or an
  // explicit Overall (?overall=1, the sampled view).
  const searching = !embedded && !runScoped && scope.kind === 'overall' && params.get('overall') !== '1'
  const setScope = useCallback(sc => {
    if (embedded) { navigate(topologyUrl(sc)); return }
    const p = withScope(params, sc); p.delete('overall')
    if (sc.kind === 'overall') p.set('overall', '1')
    setParams(p); setSel('')
  }, [params, setParams, embedded, navigate])
  const openRun = useCallback(id => navigate(scopeUrl('/runs/topology', runScope(id))), [navigate])
  const setRange = useCallback(r => { const p = new URLSearchParams(params); p.set('range', r); setParams(p) }, [params, setParams])
  const toSearch = useCallback(() => { setParams(new URLSearchParams()); setSel('') }, [setParams])
  const [f, setF] = useState(() => ({ ...DEFAULTS, metric: METRIC_IDS.includes(params.get('metric')) ? params.get('metric') : 'cost' }))
  const [limit, setLimit] = useState(60)
  const [readCap, setReadCap] = useState(30)
  const [sel, setSel] = useState('')
  const [expanded, setExpanded] = useState(() => new Set())
  const [tableView, setTableView] = useState(false)
  const [view, setView] = useState({ k: 1, x: 0, y: 0 })
  const [size, setSize] = useState({ w: 0, h: 0 })
  const [fitTick, setFitTick] = useState(0)
  const wantTools = f.showTools || f.showMcp
  const d = useTopologyData(scope, readCap, wantTools, 16, !searching)

  const runs = useMemo(() => (d.runs || []).filter(r => !f.client || r.client === f.client), [d.runs, f.client])
  const trees = useMemo(() => d.trees.filter(t => !f.client || t.run.client === f.client), [d.trees, f.client])
  const full = useMemo(() => buildTopology({ runs, trees, toolRows: d.toolRows }), [runs, trees, d.toolRows])
  const graph = useMemo(() => selectGraph(full, { ...f, limit, expanded, keep: sel ? [sel] : [] }), [full, f, limit, expanded, sel])
  const lay = useMemo(() => layoutGraph(graph.nodes, graph.edges), [graph])
  const node = graph.nodes.find(x => x.id === sel) || null
  const failedEdge = graph.edges.find(e => e.failed)
  const delegating = (d.runs || []).filter(r => Number(r.subagents) > 0).length

  const sig = `${graph.nodes.map(x => x.id).join('|')}#${Math.round(size.w / 40)}#${fitTick}`
  useEffect(() => { if (size.w) setView(fitView(lay, size, 12, 0.62)) }, [sig]) // eslint-disable-line react-hooks/exhaustive-deps
  const onFit = useCallback(() => setView(fitView(lay, size)), [lay, size])
  const onZoom = useCallback(fct => setView(v => zoomAt(v, fct, size.w / 2, size.h / 2)), [size])
  const onToggle = useCallback(id => setExpanded(s => { const n = new Set(s); if (n.has(id)) n.delete(id); else n.add(id); return n }), [])
  const typeIds = full.nodes.filter(x => x.kind === 'type').map(x => x.id)
  const select = useCallback(id => {
    setSel(id)
    const p = lay.pos[id]
    if (id && p && size.w) setView(v => {
      const sx = p.x * v.k + v.x; const sy = p.y * v.k + v.y
      return sx < 0 || sy < 0 || sx + p.w * v.k > size.w || sy + p.h * v.k > size.h ? centerOn(v, p, size) : v
    })
  }, [lay, size])
  const setFilters = useCallback(fn => { setF(fn); setLimit(60) }, [])

  const empty = d.runs && !d.runs.length
  const capped = !runScoped && d.runs && d.runs.length >= RUN_LIST_LIMIT
  const runName = scope.kind === 'run' && d.runs && d.runs[0] ? (d.runs[0].title || d.runs[0].name || '') : ''
  const scopeNote = runScoped ? 'Agent tree, tools, MCP servers and models of the run(s), read in full.'
    : `${d.runs ? `${d.runs.length} run(s) read${capped ? ` (the newest ${RUN_LIST_LIMIT}: more exist in range)` : ''}. ` : ''}${sampleNote(Math.min(readCap, delegating), delegating)}`
  return (
    <div className="space-y-4">
      {embedded ? null : <PageFrame heading={<h1 className="text-lg font-bold text-white">Topology</h1>}>
        <div className="cc-text-label text-gray-500 font-mono"><InfoTip label="What this page shows">Which agents delegate to which, and which tools, MCP servers and models they use: how often, at what cost, how slowly.</InfoTip> <Link to="/runs/heatmap?tab=a2a" className="text-cyan-300 hover:underline">As a matrix</Link></div>
      </PageFrame>}
      {searching ? <RunSearch range={scope.range || DEFAULT_RANGE} setRange={setRange} onOpen={openRun} onOverall={() => setScope(overallScope(scope.range))} /> : null}
      {searching ? null : <div className="text-xs font-mono text-gray-300" data-testid="topology-source">
        {scope.kind === 'run' ? <>Built from run <EntityLink bare kind="run" id={scope.runId} className="text-cyan-300 hover:underline" />{runName ? <> · {runName}</> : null} <span className="text-gray-500">({scope.runId})</span></>
          : scope.kind === 'runs' ? <>Built from {scope.runIds.length} selected runs: {scope.runIds.map((id, i) => <React.Fragment key={id}>{i ? ', ' : ''}<EntityLink bare kind="run" id={id} className="text-cyan-300 hover:underline" /></React.Fragment>)}</>
            : <>Overall view (sampled): built from the runs listed under "Runs this graph was built from", not from every run. {embedded ? null : <button type="button" className="text-cyan-300 hover:underline" onClick={toSearch} data-testid="topology-to-search">Search for a run instead</button>}</>}
        {runScoped && !embedded ? <> · <button type="button" className="text-cyan-300 hover:underline" onClick={toSearch} data-testid="topology-to-search">Search for another run</button></> : null}
      </div>}
      {searching ? null : <ScopeBar scope={scope} setScope={setScope} view="topology" overallLabel="Overall view (sampled)" clients={clientsOf(d.runs)} runName={runName} note={scopeNote}>
        {scope.kind === 'run' && !embedded ? <EntityLink bare kind="run" id={scope.runId} tab="agents" className="text-[11px] font-mono text-cyan-300 hover:underline"><>Open the run →</></EntityLink> : null}
        {scope.kind === 'run' && embedded ? <Link to={scopeUrl('/runs/topology', scope)} className="text-[11px] font-mono text-cyan-300 hover:underline" data-testid="open-topology-page">Open on the Topology page →</Link> : null}
        {scope.kind === 'run' ? <Link to={scopeUrl('/runs/lineage', scope)} className="text-[11px] font-mono text-cyan-300 hover:underline">Its lineage →</Link> : null}
        {!runScoped ? <Link to={scopeUrl('/runs/lineage', overallScope(scope.range))} className="text-[11px] font-mono text-cyan-300 hover:underline">Overall lineage →</Link> : null}
      </ScopeBar>}
      {d.error ? <div className="text-xs text-red-400 font-mono">{d.error}</div> : null}
      {!searching && !d.runs && !d.error ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading runs…</div> : null}
      {!searching && empty ? <div className="glass-card p-6 text-xs text-gray-500 font-mono text-center" data-testid="topology-empty">No run in this scope, so there is no topology to draw. Try a longer range or widen to Overall.</div> : null}
      {!searching && d.runs && !empty ? (
        <div className="grid grid-cols-1 xl:grid-cols-[minmax(0,1fr)_330px] gap-4">
          <div className="glass-card p-3 space-y-3 min-w-0" data-testid="topology-graph">
            <TopologyToolbar f={f} setF={setFilters} clients={scope.kind === 'agent' ? [] : clientsOf(d.runs)} win={win} setWin={() => {}} windows={[]}
              shown={graph.nodes.length} total={graph.total} hidden={graph.hidden} onMore={() => setLimit(l => l + 60)} onFit={onFit} onZoom={onZoom}
              tableView={tableView} setTableView={setTableView} onCollapseAll={() => { setExpanded(new Set()); setFitTick(t => t + 1) }} onExpandAll={() => { setExpanded(new Set(typeIds)); setFitTick(t => t + 1) }} />
            <div className="text-[11px] font-mono space-y-0.5" data-testid="topology-status">
              {d.reading ? <div className="text-cyan-400 animate-pulse">Reading agent trees ({d.done} of {d.targets.length})…</div> : null}
              {d.treeError ? <div className="text-amber-300">{d.treeError}</div> : null}
              {d.toolsReading ? <div className="text-cyan-400 animate-pulse">Reading tool calls ({d.toolsDone} of {d.toolTargetN} runs)…</div> : null}
              {!runScoped && delegating > readCap && !d.reading ? (
                <div className="text-gray-400">{sampleNote(Math.min(readCap, delegating), delegating)} This is a sample, not the whole range. <button type="button" className="text-cyan-300 hover:underline" onClick={() => setReadCap(c => c + 30)}>Read 30 more</button></div>
              ) : null}
              {wantTools && !d.toolsReading && !d.reading && d.toolTargetN ? (
                <div className="text-gray-500">{full.hasTools ? `Tools and MCP servers read from ${runScoped ? 'the selected run(s)' : `the ${d.toolTargetN} costliest run(s) of the scope (a sample)`}.` : 'No data available: no tool calls were recorded for the runs read.'}{d.toolsFailed ? ` ${d.toolsFailed} run(s) could not be read.` : ''}</div>
              ) : null}
              {!runScoped ? <div className="text-gray-500">Counts, cost and latency over every run in the range are not aggregated: <NoData id="topo.overall_sampled" compact /> (the figures above come from the sample stated).</div> : null}
              {!wantTools ? <div className="text-gray-500">Tools and MCP servers are off: nothing is read for them.</div> : null}
            </div>
            {graph.nodes.length ? (tableView
              ? <TopologyTable graph={graph} metric={f.metric} sel={sel} onSelect={select} />
              : <TopologyCanvas graph={graph} lay={lay} metric={f.metric} sel={sel} onSelect={select} onToggle={onToggle} onOpenRun={id => navigate(runLink(id, 'agents'))} view={view} setView={setView} onSize={setSize} />
            ) : (
              <div className="text-xs text-gray-500 font-mono py-6 text-center" data-testid="topology-nothing">{d.reading ? 'Reading…' : 'No node matches these filters. Clear a filter or lower the minimum call count.'}</div>
            )}
            {!tableView ? <TopologyLegend metric={f.metric} /> : null}
            <div className="text-[10px] text-gray-600 font-mono">
              What an edge is <InfoTip label="What an edge means">Edge = delegation (a subagent spawned by the agent on its left), a tool call, or model use; the figure is how many, and what they cost. Subagents are grouped by type; open a type to see its runs.
              Side calls are not delegation. Cross-organisation A2A calls are not drawn here.</InfoTip>
            </div>
            <Collapsible title="Key" summary="what the boxes and lines mean" defaultOpen={false} testid="topology-key-panel">
            <div className="text-[10px] text-gray-500 font-mono space-y-0.5" data-testid="topology-key">
              <div><b className="text-gray-300">Key:</b> box = an agent (or subagent type) of this install; an agent of another organisation would be a dashed box, but cross-organisation calls are not recorded. A dashed box here is an MCP server.</div>
              <div>Green "● live" = has an active run · <NoCell id="topo.flags" label="Suspected = flagged: not captured" /></div>
              <div><NoCell id="topo.suspected" label="Suspected flag per agent: not captured" /> · <NoCell id="topo.incident" label="Open incident for an agent: not captured" /></div>
              <div>Line thickness grows with the number of hand-offs or calls · dashed red line = some failed.</div>
            </div>
            </Collapsible>
            <Guide answers="The shape of delegation: who spawns whom, which tools and models they use, and where the spend goes."
              watch="One subagent type taking most hand-offs and cost, long chains, a tool with many errors, or failed (red dashed) edges."
              healthy={!failedEdge} action={failedEdge ? { label: 'Open the runs with failed hand-offs', to: idsUrl(failedEdge.runIds, win) } : null} />
          </div>
          <aside className="glass-card p-3 space-y-3 min-w-0" aria-label="Topology detail">
            {!tableView && graph.nodes.length ? <MiniMap lay={lay} graph={graph} view={view} size={size} onCenter={(x, y) => setView(v => ({ ...v, x: size.w / 2 - x * v.k, y: size.h / 2 - y * v.k }))} /> : null}
            <TopologyDetail node={node} graph={graph} win={win} onSelect={select} toolsOn={wantTools} toolsLoaded={!d.toolsReading && full.hasTools} />
          </aside>
        </div>
      ) : null}
      {searching || !d.runs || !d.runs.length ? null : <details className="glass-card p-3 text-[11px] font-mono text-gray-400" data-testid="topology-runs-used">
        <summary className="cursor-pointer text-gray-300">Runs this graph was built from ({d.runs.length}{runScoped ? '' : ', the sample read'})</summary>
        <ul className="mt-2 grid grid-cols-1 md:grid-cols-2 gap-x-4 gap-y-0.5">
          {d.runs.slice(0, 100).map(r => <li key={r.run_id}><EntityLink bare kind="run" id={r.run_id} className="text-cyan-300 hover:underline" /> {r.title || r.client || ''}</li>)}
        </ul>
        {d.runs.length > 100 ? <div className="text-gray-500 mt-1">The first 100 of {d.runs.length} are listed.</div> : null}
      </details>}
      {embedded || searching ? null : <Section title="Cross-org edges and trust" testid="topology-trust"
        guide={{ answers: 'Which outside agents may call ours, and are both sides agreed?', watch: 'a pair where only one key is present', allowed: false, denyReason: 'Needs sharing agreements, which are not recorded', action: { label: 'Review sharing agreements', to: '/admin/grants' } }}>
        <NoData id="topo.trust" />
        <NoData id="topo.cross_org" />
      </Section>}
    </div>
  )
}
