import React, { useEffect, useMemo, useState } from 'react'
import InfoTip from '../ds/InfoTip'
import { Link, useNavigate } from 'react-router-dom'
import ScopeBar from '../ds/ScopeBar'
import { runScope, scopeUrl, overallScope, topologyUrl } from '../../ds/scope'
import { useStore } from '../../store'
import Guide from '../ds/Guide'
import NoData from '../ds/NoData'
import ConfirmDialog from '../ds/ConfirmDialog'
import { HeatLegend } from '../ds/Heat'
import { heatLevel, heatStyle } from '../../ds/heat'
import { noDataText } from '../../ds/capture/registry'
import { usePlannedShown } from '../../ds/capture/usePlanned'
import { arr, fmtUsd, fetchJson, errText, runTabUrl } from '../../runsShared'
import {
  COLOUR_BY, PERCENTILES, DEPTHS, MIN_CALLS_OPTIONS, SHOW_MORE_STEP, buildToolGraph, callouts, metricValue, metricNote, fmtMetric, serverTools,
  layout, filterGraph, suggestMinCalls, labelledEdges, handoffEdges, edgeKey, metricOf, nodeTags, nodeText, canPauseNode,
} from '../../ds/toolGraph'

const KIND_LABEL = { agent: 'agent', tool: 'tool', mcp: 'MCP server' }
const START_TOOLS = 15
// No endpoint pauses a tool yet (see capture item exec.pause_tool); when one exists, set this to an async function(node).
const PAUSE_TOOL = null

const seg = (on) => `px-2 py-1 text-xs font-mono rounded ${on ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'}`

function Group({ name, children }) {
  return (
    <div className="flex items-center gap-1.5" role="group" aria-label={name}>
      <span className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">{name}</span>
      {children}
    </div>
  )
}

/* Execution graph of one run (the "Agents and tools" view of the Execution Trace tab): the main agent, its subagents, the
   tools they called and the MCP servers behind some of them (GET /api/runs/{id}/tool-graph + /agents, handoffs from the
   Run page). Edge = calls from an agent; dashed grey = delegation, dashed violet = handoff of a file between agents.
   Colour is a 0-4 level that is also printed as 'L<n>' and the value; metrics without data say so in words.
   A large graph is cut down: a minimum-calls filter, edge labels for the busiest edges only, a cap on drawn tools with
   'Show more'. */
export default function RunToolGraph({ runId, handoffs = null }) {
  const plannedShown = usePlannedShown()   // the Agent scope and the Pause tool button are not built: shown only with Show planned features
  const navigate = useNavigate()
  const debounced = useStore((s) => s.debouncedEventCount)
  const user = useStore((s) => s.user)
  const isAdmin = !!user && user.role === 'admin'
  const [colour, setColour] = useState('latency')
  const [pct, setPct] = useState('p95')
  const [depth, setDepth] = useState(null)
  const [minOverride, setMinOverride] = useState(null)
  const [cap, setCap] = useState(START_TOOLS)
  const [allLabels, setAllLabels] = useState(false)
  const [sel, setSel] = useState('')
  const [askPause, setAskPause] = useState(null)
  const [pauseResult, setPauseResult] = useState('')
  const [state, setState] = useState({ id: '', rows: null, agents: null, error: null })
  useEffect(() => {
    let dead = false
    Promise.all([fetchJson(`/api/runs/${runId}/tool-graph`), fetchJson(`/api/runs/${runId}/agents`)])
      .then(([g, a]) => { if (!dead) setState({ id: runId, rows: g, agents: a, error: null }) })
      .catch((e) => { if (!dead) setState((cur) => ({ ...cur, id: runId, error: errText(e) })) })
    return () => { dead = true }
  }, [runId, debounced])
  const ready = state.id === runId && state.rows && state.agents
  const metric = metricOf(colour, pct)
  const full = useMemo(() => (ready ? buildToolGraph(arr(state.rows.rows), arr(state.agents.agents), { maxTools: Infinity }) : null), [ready, state.rows, state.agents])
  const autoMin = useMemo(() => (full ? suggestMinCalls(full) : 1), [full])
  const minCalls = minOverride === null ? autoMin : minOverride
  const view = useMemo(() => {
    if (!full) return null
    const f = filterGraph(full, { depth, minCalls, maxTools: cap })
    const ids = new Set(f.nodes.map((n) => n.id))
    const hand = handoffEdges(handoffs && handoffs.notes, f.nodes.filter((n) => n.type === 'agent').map((n) => n.id)).filter((e) => ids.has(e.from) && ids.has(e.to))
    return { ...f, edges: [...f.edges, ...hand] }
  }, [full, depth, minCalls, cap, handoffs])
  const lay = useMemo(() => (view ? layout(view, { rowH: 62, h: 52, w: 176, toolX: 470 }) : null), [view])
  const co = useMemo(() => (full ? callouts(full) : null), [full])
  const max = useMemo(() => (view ? view.nodes.reduce((m, x) => Math.max(m, metricValue(x, metric) || 0), 0) : 0), [view, metric])
  const maxCalls = useMemo(() => (view ? view.edges.reduce((m, e) => Math.max(m, e.type === 'call' ? e.calls : 0), 1) : 1), [view])
  const labels = useMemo(() => (view ? labelledEdges(view.edges, { selectedId: sel, showAll: allLabels }) : new Set()), [view, sel, allLabels])
  if (state.error && !ready) return <div className="text-xs text-red-400 font-mono">{state.error}</div>
  if (!ready) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading graph…</div>
  const allTools = full.nodes.filter((x) => x.type !== 'agent')
  if (!allTools.length) {
    return <div className="glass-card p-6 text-xs text-gray-500 font-mono text-center" data-testid="graph-empty">No tool or MCP calls were recorded for this run, so there is nothing to draw between agents and tools.</div>
  }
  const drawnTools = view.nodes.filter((x) => x.type !== 'agent')
  const node = view.nodes.find((x) => x.id === sel) || full.nodes.find((x) => x.id === sel) || null
  const edgesOf = node ? view.edges.filter((e) => e.type === 'call' && (e.from === node.id || e.to === node.id)) : []
  const label = (id) => (full.nodes.find((x) => x.id === id) || {}).label || id
  const failing = allTools.some((x) => x.errors > 0)
  const nodeMetric = (x) => metricValue(x, metric)
  const metricName = COLOUR_BY.find((m) => m.id === colour).label + (colour === 'latency' ? ` ${pct.toUpperCase()}` : '')
  const tip = (x) => `${x.label} (${KIND_LABEL[x.type]}): ${x.calls} call(s), ${metricName} ${fmtMetric(nodeMetric(x), metric)}${nodeTags(x, co).length ? `, ${nodeTags(x, co).join(', ')}` : ''}`
  const root = (state.agents && state.agents.run_id) || runId
  const turnsLink = node && node.type === 'agent' ? runTabUrl(root, 'turns', { agent: node.id }) : runTabUrl(root, 'turns')
  const pauseWhy = !isAdmin ? 'needs the manage privilege (ask an admin)' : PAUSE_TOOL ? '' : noDataText('exec.pause_tool').why.replace('Not captured yet: ', '')
  const hid = view.hidden
  const hiddenParts = [hid.lowCalls ? `${hid.lowCalls} below ${minCalls} call(s)` : '', hid.cap ? `${hid.cap} more past the cap` : '', hid.depth ? `${hid.depth} deeper agent(s)` : ''].filter(Boolean)

  const callout = (kind, n) => {
    const slow = kind === 'slow'
    const tool = canPauseNode(n)
    return (
      <div key={kind} className={`rounded p-2 border ${slow ? 'bg-cyan-900/20 border-cyan-700/40' : 'bg-red-900/20 border-red-700/40'}`} data-testid={`callout-${kind}`}>
        <div className="text-[10px] uppercase tracking-wider text-gray-400">{slow ? 'Slowest' : 'Most errors'}</div>
        <button type="button" onClick={() => setSel(n.id)} className="text-left text-gray-100 hover:underline">{n.label}</button>
        <div className="text-gray-400">{slow ? `P95 ${fmtMetric(n.p95_ms, 'p95')} over ${n.calls} call(s), the longest in the graph.` : `${fmtMetric(n.errors / n.tracked_calls, 'errors')} of its calls failed (${n.errors} of ${n.tracked_calls} recorded).`}</div>
        <div className="flex flex-wrap gap-x-3 gap-y-1 mt-1">
          {slow ? (
            <>
              <Link to={runTabUrl(root, 'health')} className="text-cyan-300 hover:underline">Open slow calls →</Link>
              <Link to="/quality/results" className="text-cyan-300 hover:underline">Test a fix →</Link>
            </>
          ) : (
            <>
              <Link to={runTabUrl(root, 'health')} className="text-cyan-300 hover:underline">Open failing calls →</Link>
              {isAdmin ? <Link to="/admin/grants" className="text-cyan-300 hover:underline">Review grants →</Link>
                : <span aria-disabled="true" title="Grants are managed by admins" className="text-gray-600 cursor-not-allowed">Review grants (not available: needs the manage privilege)</span>}
              {tool && (plannedShown || !isAdmin || PAUSE_TOOL) ? (
                <span className="inline-flex flex-wrap items-center gap-1">
                  <button type="button" disabled={!!pauseWhy} aria-disabled={!!pauseWhy} title={pauseWhy || `Pause ${n.label} for everyone`}
                    onClick={() => setAskPause(n)} className="px-2 py-0.5 rounded bg-white/5 text-gray-200 disabled:text-gray-600 disabled:cursor-not-allowed">Pause tool</button>
                  {pauseWhy ? <span className="text-gray-600">(not available: {pauseWhy})</span> : null}
                </span>
              ) : tool ? null : <Link to="/quality/results" className="text-cyan-300 hover:underline">Test a fix →</Link>}
            </>
          )}
        </div>
        {!slow && pauseResult ? <div className="text-gray-300 mt-1">{pauseResult}</div> : null}
      </div>
    )
  }

  return (
    <div className="space-y-3" data-testid="tool-graph">
      <ScopeBar scope={runScope(runId)} setScope={(sc) => navigate(topologyUrl(sc.kind === 'run' ? sc : overallScope(sc.range)))} view="toolgraph"
        note="The graph of one run. Widening opens the overall Topology, which aggregates many runs.">
        <Link to={topologyUrl(runScope(runId))} className="text-[11px] font-mono text-cyan-300 hover:underline">Topology of this run →</Link>
        <Link to={scopeUrl('/runs/lineage', runScope(runId))} className="text-[11px] font-mono text-cyan-300 hover:underline">Lineage of this run →</Link>
      </ScopeBar>
      <div className="glass-card p-3 space-y-3">
        <div className="flex flex-wrap items-center gap-x-5 gap-y-2" data-testid="graph-controls">
          <Group name="Scope">
            <button type="button" aria-pressed="true" className={seg(true)}>This run</button>
            {plannedShown ? <button type="button" disabled aria-disabled="true" title={noDataText('exec.agent_scope').why} className={`${seg(false)} cursor-not-allowed text-gray-600`}>Agent level, 7 days</button> : null}
            {plannedShown ? <span className="text-[10px] font-mono text-gray-600" data-testid="scope-reason">(not available: {noDataText('exec.agent_scope').why.replace('Not captured yet: ', '')})</span> : null}
          </Group>
          <Group name="Colour and label by">
            {COLOUR_BY.map((m) => <button key={m.id} type="button" aria-pressed={colour === m.id} onClick={() => setColour(m.id)} className={seg(colour === m.id)}>{m.label}</button>)}
            {colour === 'latency' ? (
              <select value={pct} onChange={(e) => setPct(e.target.value)} aria-label="Latency percentile" className="bg-black/40 border border-white/10 rounded px-1 py-1 text-[11px] text-gray-300 font-mono">
                {PERCENTILES.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
              </select>
            ) : null}
          </Group>
          <Group name="Subagent depth">
            {DEPTHS.map((d) => <button key={String(d.id)} type="button" aria-pressed={depth === d.id} onClick={() => setDepth(d.id)} className={seg(depth === d.id)}>{d.label}</button>)}
          </Group>
          <Group name="Minimum calls">
            <select value={minCalls} onChange={(e) => setMinOverride(Number(e.target.value))} aria-label="Minimum calls" className="bg-black/40 border border-white/10 rounded px-1 py-1 text-[11px] text-gray-300 font-mono">
              {MIN_CALLS_OPTIONS.map((o) => <option key={o} value={o}>{o === 1 ? 'all (1+)' : `${o}+ calls`}</option>)}
            </select>
          </Group>
          <label className="flex items-center gap-1.5 text-[11px] font-mono text-gray-400">
            <input type="checkbox" checked={allLabels} onChange={(e) => setAllLabels(e.target.checked)} /> Show all labels
          </label>
          <HeatLegend />
        </div>
        <div className="text-[10px] text-gray-500 font-mono">
          {metricNote(metric)} Showing {drawnTools.length} of {allTools.length} tool and MCP node(s)
          {hiddenParts.length ? ` (hidden: ${hiddenParts.join(', ')})` : ''}. Edge labels: {allLabels ? 'all' : 'the busiest edges and the selected node'}.
          {minOverride === null && autoMin > 1 ? ` Minimum calls set to ${autoMin} because the graph is large.` : ''}
        </div>
        {colour === 'class' ? <NoData id="exec.data_class" /> : null}
        {colour === 'quality' ? <NoData id="exec.quality" /> : null}

        <div className="grid grid-cols-1 xl:grid-cols-[minmax(0,1fr)_320px] gap-3">
          <div className="overflow-auto">
            <svg width={lay.width} height={lay.height} role="img" aria-label={`Execution graph: ${view.nodes.length - drawnTools.length} agents, ${drawnTools.length} tools and MCP servers with call counts. Node text gives the level and value of ${metricName}.`}>
              <defs>
                <marker id="rtg-arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto"><path d="M0 0L8 4L0 8z" fill="#64748b" /></marker>
                <marker id="rtg-arrow-h" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto"><path d="M0 0L8 4L0 8z" fill="#a78bfa" /></marker>
              </defs>
              {view.edges.map((e) => {
                const a = lay.pos[e.from]; const b = lay.pos[e.to]
                if (!a || !b) return null
                const x1 = a.x + a.w; const y1 = a.y + a.h / 2; const x2 = b.x; const y2 = b.y + b.h / 2
                const mx = (x1 + x2) / 2
                const delegate = e.type === 'delegate'
                const handoff = e.type === 'handoff'
                const active = sel && (e.from === sel || e.to === sel)
                const d = delegate ? `M${a.x + 10} ${a.y + a.h} L${a.x + 10} ${b.y + b.h / 2} L${b.x} ${b.y + b.h / 2}`
                  : handoff ? `M${x1} ${y1} C ${x1 + 46} ${y1}, ${x1 + 46} ${y2}, ${b.x + b.w} ${y2}` : `M${x1} ${y1} C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}`
                return (
                  <g key={edgeKey(e)} opacity={sel && !active ? 0.2 : 0.9}>
                    <path d={d} fill="none" stroke={handoff ? '#a78bfa' : e.errors ? '#f87171' : '#64748b'} strokeWidth={delegate || handoff ? 1.5 : 1 + 3 * e.calls / maxCalls}
                      strokeDasharray={delegate ? '4 3' : handoff ? '6 4' : undefined} markerEnd={handoff ? 'url(#rtg-arrow-h)' : 'url(#rtg-arrow)'} />
                    {handoff ? <text x={x1 + 30} y={(y1 + y2) / 2} fontSize="10" fontFamily="monospace" fill="#c4b5fd">handoff ×{e.calls}</text> : null}
                    {e.type === 'call' && labels.has(edgeKey(e)) ? <text x={mx} y={(y1 + y2) / 2 - 4} textAnchor="middle" fontSize="10" fontFamily="monospace" fill="#cbd5e1">{e.calls}{e.errors ? ` (${e.errors} failed)` : ''}</text> : null}
                  </g>
                )
              })}
              {view.nodes.map((x) => {
                const p = lay.pos[x.id]
                if (!p) return null
                const v = nodeMetric(x)
                const lvl = v === null ? null : heatLevel(v, max)
                const s = heatStyle(lvl === null ? 0 : lvl)
                const on = sel === x.id
                const tags = nodeTags(x, co)
                const vt = x.type === 'agent' && x.calls === 0 && colour !== 'cost' && colour !== 'quality' && colour !== 'class' ? 'no tool calls' : fmtMetric(v, metric)
                return (
                  <g key={x.id} transform={`translate(${p.x},${p.y})`} tabIndex={0} role="button" aria-label={tip(x)} onClick={() => setSel(on ? '' : x.id)}
                    onKeyDown={(ev) => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); setSel(on ? '' : x.id) } }} style={{ cursor: 'pointer' }}>
                    <title>{tip(x)}</title>
                    <rect width={p.w} height={p.h} rx="6" fill="#111827" stroke={on ? '#e5e7eb' : '#374151'} strokeWidth={on ? 2 : 1} strokeDasharray={x.type === 'mcp' ? '5 3' : undefined} />
                    <rect x="1" y="1" width={p.w - 2} height={p.h - 2} rx="5" fill={s.bg} />
                    <text x="8" y="16" fontSize="11" fontFamily="monospace" fill="#e5e7eb">{x.label.length > 22 ? `${x.label.slice(0, 21)}…` : x.label}</text>
                    <text x="8" y="31" fontSize="10" fontFamily="monospace" fill={s.fg}>{nodeText(lvl, vt)}</text>
                    <text x="8" y="45" fontSize="9" fontFamily="monospace" fill={tags.length ? '#ffffff' : s.fg}>{tags.length ? tags.join(' · ') : KIND_LABEL[x.type]}</text>
                  </g>
                )
              })}
            </svg>
            <div className="flex flex-wrap items-center gap-3 mt-1">
              {hid.cap > 0 ? <button type="button" onClick={() => setCap((c) => c + SHOW_MORE_STEP)} className="text-[11px] font-mono text-cyan-300 hover:underline" data-testid="graph-show-more">Show more ({hid.cap} more tool / MCP node(s))</button> : null}
              {cap > START_TOOLS ? <button type="button" onClick={() => setCap(START_TOOLS)} className="text-[11px] font-mono text-gray-400 hover:underline">Show fewer</button> : null}
              {hid.lowCalls > 0 ? <button type="button" onClick={() => setMinOverride(1)} className="text-[11px] font-mono text-gray-400 hover:underline">Include the {hid.lowCalls} node(s) below the minimum</button> : null}
            </div>
            <div className="mt-2 text-[10px] font-mono text-gray-500 space-y-0.5" data-testid="graph-key">
              <div>Key <InfoTip label="How to read the graph">
              <div>Number after L = level 0 to 4 for the chosen metric, then the real value.</div>
              <div>"LIVE" = running now · "Suspected" = flagged <NoData id="exec.suspected" compact /></div>
              <div>Thick line + "critical path" = the slowest chain <NoData id="exec.critical_path" compact /></div>
              <div>Dashed grey line = delegation · dashed violet line = handoff · dashed box = MCP server · line thickness = calls</div>
              <div>"not scored" = this node type has no quality score</div></InfoTip></div>
            </div>
          </div>

          <aside className="space-y-3 text-xs font-mono" data-testid="graph-callouts">
            {co.slowest ? callout('slow', co.slowest) : <div><div className="text-[10px] uppercase tracking-wider text-gray-500">Slowest</div><div className="text-gray-500">No ended calls to time.</div></div>}
            {co.errorProne ? callout('err', co.errorProne) : (
              <div><div className="text-[10px] uppercase tracking-wider text-gray-500">Most errors</div>
                <div className="text-gray-500">{allTools.some((x) => x.tracked_calls > 0) ? 'No recorded failures.' : 'Call outcomes were not recorded.'}</div></div>
            )}
            {node ? (
              <div className="border-t border-white/10 pt-2 space-y-1" data-testid="graph-detail">
                <div className="text-sm font-bold text-white break-words">{node.label}</div>
                <div className="text-gray-400">{KIND_LABEL[node.type]}{node.running ? ' · LIVE' : ''} · {node.calls} call(s){node.open ? ` · ${node.open} still open` : ''}</div>
                {node.type === 'agent' ? <div className="text-gray-400">{fmtUsd(node.cost_usd)} · {node.running ? 'running now' : node.agentStatus || ''}</div> : null}
                <div className="text-gray-400">Latency P50 {fmtMetric(node.p50_ms, 'p50')} · P95 {fmtMetric(node.p95_ms, 'p95')} · P99 {fmtMetric(node.p99_ms, 'p99')}</div>
                <div className="text-gray-400">Error rate {fmtMetric(metricValue(node, 'errors'), 'errors')}{node.tracked_calls ? ` (${node.errors} of ${node.tracked_calls} recorded)` : ''}</div>
                {node.type !== 'agent' ? <div className="text-gray-400">Cost: <NoData id="exec.tool_cost" compact /></div> : null}
                <div className="text-gray-400">Quality: not scored <NoData id="exec.quality" compact /></div>
                <div className="text-gray-400">Data classes handled: <NoData id="exec.data_class" compact /></div>
                {node.type === 'mcp' ? (
                  <ul className="text-gray-400">{serverTools(state.rows.rows, node.label).slice(0, 8).map((t) => <li key={t.name}>{t.name.replace(/^mcp__[^_]+(?:_[^_]+)*__/, '')}: {t.calls}</li>)}</ul>
                ) : null}
                <ul className="text-gray-400">{edgesOf.slice(0, 8).map((e) => <li key={edgeKey(e)}>{label(e.from)} → {label(e.to)}: {e.calls}{e.errors ? `, ${e.errors} failed` : ''}</li>)}</ul>
                <div className="flex flex-wrap gap-x-3">
                  <Link to={turnsLink} className="text-cyan-300 hover:underline">Open the turn →</Link>
                  <Link to={runTabUrl(root, 'heatmap')} className="text-cyan-300 hover:underline">Open in heatmap →</Link>
                  <Link to={runTabUrl(root, 'lineage')} className="text-cyan-300 hover:underline" data-testid="node-lineage-link">Lineage of this run →</Link>
                </div>
              </div>
            ) : <div className="text-gray-600">Select a node for its figures, the turn and the heatmap.</div>}
          </aside>
        </div>
        <div className="text-[10px] text-gray-500 font-mono" data-testid="embedded-note">
          <span className="text-gray-400">Embedded (SDK) agents:</span> <InfoTip label="Embedded agents">only calls that go through the proxy are shown. Work done inside the agent's own process (local functions, private tools) is not reported and appears as a gap. Quality is scored on model calls only; tools and MCP servers show "not scored".</InfoTip>
          {state.rows.truncated ? ' Result truncated.' : ''}
        </div>
        <Guide answers="Which agent calls which tool or MCP server, how often, and where time or failures concentrate."
          watch="A tool whose P95 dwarfs the rest, or an error rate above a few percent (levels 3 and 4)."
          healthy={!failing && !(co.slowest && co.slowest.p95_ms >= 5000)}
          action={{ label: failing ? 'Open failing calls' : 'Open the slowest calls', to: runTabUrl(root, 'health') }} />
      </div>
      {askPause ? (
        <ConfirmDialog title={`Pause ${askPause.label} for everyone?`} danger confirmLabel="Pause tool"
          body="Calls to this tool are held until it is resumed."
          onConfirm={() => PAUSE_TOOL(askPause)} onClose={(out) => { setAskPause(null); if (out !== undefined) setPauseResult(String(out)) }} />
      ) : null}
    </div>
  )
}
