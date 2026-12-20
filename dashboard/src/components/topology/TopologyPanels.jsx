import React from 'react'
import { Link } from 'react-router-dom'
import Guide from '../ds/Guide'
import InfoTip from '../ds/InfoTip'
import ShowMore from '../ds/ShowMore'
import { Seg } from '../ds/Wf'
import { fmtUsd, fmtTokens } from '../../runsShared'
import { METRICS, KINDS, fmtMetric, fmtMs, latencyKind, metricValue, topEntries, edgeText, runLink } from '../../ds/topologyModel'
import { visibleRect } from '../../ds/topologyLayout'
import { scopeUrl, runScope, runsScope, overallScope, MAX_SELECTED_RUNS, topologyUrl } from '../../ds/scope'

const btn = 'px-2 py-1 text-xs font-mono rounded border border-white/10 text-gray-300 hover:text-white hover:border-white/30 disabled:opacity-40 disabled:cursor-not-allowed'
const chk = 'flex items-center gap-1.5 text-[11px] font-mono text-gray-300 cursor-pointer select-none'
const idsUrl = (ids, win) => `/runs?window=${win}&ids=${ids.slice(0, 50).join(',')}`

/** Toolbar: a normal flow row above the canvas (never positioned over it). */
export function TopologyToolbar({ f, setF, clients, win, setWin, windows, shown, total, hidden, onMore, onFit, onZoom, tableView, setTableView, onCollapseAll, onExpandAll }) {
  const set = k => v => setF(s => ({ ...s, [k]: v }))
  return (
    <div className="space-y-2" data-testid="topology-toolbar">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <Seg label="Metric" value={f.metric} options={METRICS} onChange={set('metric')} />
        {windows.length ? <div className="flex gap-1" role="group" aria-label="Time range">
          {windows.map(w => <button key={w.id} type="button" aria-pressed={win === w.id} onClick={() => setWin(w.id)}
            className={`px-2 py-1 text-xs font-mono rounded ${win === w.id ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'}`}>{w.label}</button>)}
        </div> : null}
        <label className="flex items-center gap-1.5 text-[11px] font-mono text-gray-400">Search
          <input type="search" value={f.q} onChange={e => set('q')(e.target.value)} placeholder="agent, tool, model…" aria-label="Search nodes"
            className="w-44 bg-black/30 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 focus:outline-none focus:border-cyan-500/50" />
        </label>
      </div>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <label className="flex items-center gap-1.5 text-[11px] font-mono text-gray-400">Client
          <select value={f.client} onChange={e => set('client')(e.target.value)} aria-label="Client" className="bg-black/30 border border-white/10 rounded px-1.5 py-1 text-xs text-gray-200">
            <option value="">all</option>{clients.map(c => <option key={c} value={c}>{c}</option>)}
          </select>
        </label>
        <label className="flex items-center gap-1.5 text-[11px] font-mono text-gray-400">Min calls
          <input type="number" min="0" value={f.minCalls} onChange={e => set('minCalls')(Math.max(0, Number(e.target.value) || 0))} aria-label="Minimum call count"
            className="w-16 bg-black/30 border border-white/10 rounded px-1.5 py-1 text-xs text-gray-200" />
        </label>
        <label className={chk}><input type="checkbox" checked={f.showTools} onChange={e => set('showTools')(e.target.checked)} /> Show tools</label>
        <label className={chk}><input type="checkbox" checked={f.showMcp} onChange={e => set('showMcp')(e.target.checked)} /> Show MCP</label>
        <label className={chk}><input type="checkbox" checked={f.onlyLive} onChange={e => set('onlyLive')(e.target.checked)} /> Only live</label>
        <label className={chk} title="Runs or agents with a guard warning or block, or a failed subagent"><input type="checkbox" checked={f.onlyFlagged} onChange={e => set('onlyFlagged')(e.target.checked)} /> Only flagged</label>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-[11px] font-mono text-gray-400" data-testid="topology-count" aria-live="polite">Showing {shown} of {total} nodes{hidden ? ' (top by the metric)' : ''}</span>
        {hidden > 0 ? <button type="button" className={btn} onClick={onMore}>Show more (+60)</button> : null}
        <span className="flex-1" />
        <div className="flex items-center gap-1" role="group" aria-label="Zoom">
          <button type="button" className={btn} onClick={() => onZoom(1 / 1.25)} aria-label="Zoom out" disabled={tableView}>−</button>
          <button type="button" className={btn} onClick={() => onZoom(1.25)} aria-label="Zoom in" disabled={tableView}>+</button>
          <button type="button" className={btn} onClick={onFit} disabled={tableView}>Fit</button>
        </div>
        <button type="button" className={btn} onClick={onCollapseAll} disabled={tableView}>Collapse all</button>
        <button type="button" className={btn} onClick={onExpandAll} disabled={tableView}>Expand all</button>
        <button type="button" className={btn} aria-pressed={tableView} onClick={() => setTableView(!tableView)}>{tableView ? 'View as graph' : 'View as table'}</button>
      </div>
    </div>
  )
}

/** Legend: below the canvas, in flow. Shapes, dashes and text carry the meaning; colour only repeats it. */
export function TopologyLegend({ metric }) {
  const kinds = ['main', 'type', 'tool', 'mcp', 'model']
  const lat = metric === 'latency'
  return (
    <div className="text-[10px] font-mono text-gray-500 space-y-1" data-testid="topology-legend">
      <div className="flex flex-wrap gap-x-4 gap-y-1">
        {kinds.map(k => (
          <span key={k} className="flex items-center gap-1.5"><svg width="26" height="12" aria-hidden="true"><rect x="1" y="1" width="24" height="10" rx={k === 'tool' ? 5 : k === 'model' ? 1 : 3} fill="none" stroke="#9ca3af" strokeDasharray={k === 'mcp' ? '4 2' : undefined} /></svg>{KINDS[k].tag.toLowerCase()}</span>
        ))}
        <span className="flex items-center gap-1.5"><svg width="30" height="8" aria-hidden="true"><line x1="0" y1="4" x2="30" y2="4" stroke="#94a3b8" strokeWidth="2" /></svg>delegation (×count · cost)</span>
        <span className="flex items-center gap-1.5"><svg width="30" height="8" aria-hidden="true"><line x1="0" y1="4" x2="30" y2="4" stroke="#94a3b8" strokeWidth="2" strokeDasharray="2 4" /></svg>tool call (×calls)</span>
        <span className="flex items-center gap-1.5"><svg width="30" height="8" aria-hidden="true"><line x1="0" y1="4" x2="30" y2="4" stroke="#94a3b8" strokeWidth="2" strokeDasharray="8 3" /></svg>model use (×requests · cost)</span>
        <span className="flex items-center gap-1.5"><svg width="30" height="8" aria-hidden="true"><line x1="0" y1="4" x2="30" y2="4" stroke="#f87171" strokeWidth="2" strokeDasharray="5 3" /></svg>has failures (the label says how many)</span>
      </div>
      <div>How to read it <InfoTip label="How to read the legend and move around">
        <div>Ring = this node's share of the largest node for the chosen metric; the figure is printed in the node. "— " = No data available for that metric (for example cost of a tool, latency of a model). "● live" = running now · "⚑ n" = flagged (guard warning or block, failed subagent).</div>
        {lat ? <div>Latency: agents show the average run time, tools and MCP servers the P95 call time. Per-model latency is not recorded.</div> : null}
        <div>Zoom: Ctrl + wheel or the buttons; drag to pan; click a node to focus its edges; Escape clears.</div>
      </InfoTip></div>
    </div>
  )
}

/** Minimap + viewport: click to centre. Lives in the side column, outside the canvas. */
export function MiniMap({ lay, graph, view, size, onCenter }) {
  const W = 296; const H = 96
  if (!lay.width || !size.w) return null
  const s = Math.min(W / lay.width, H / lay.height)
  const vr = visibleRect(view, size)
  return (
    <svg width={W} height={H} className="rounded border border-white/10 bg-black/30 cursor-pointer" role="img" aria-label="Minimap of the graph; click to move the view"
      onClick={ev => { const r = ev.currentTarget.getBoundingClientRect(); onCenter((ev.clientX - r.left) / s, (ev.clientY - r.top) / s) }} data-testid="topology-minimap">
      {graph.nodes.map(x => { const p = lay.pos[x.id]; return p ? <rect key={x.id} x={p.x * s} y={p.y * s} width={Math.max(2, p.w * s)} height={Math.max(2, p.h * s)} fill="#334155" /> : null })}
      <rect x={Math.max(0, vr.x * s)} y={Math.max(0, vr.y * s)} width={Math.min(W, vr.w * s)} height={Math.min(H, vr.h * s)} fill="none" stroke="#22d3ee" strokeWidth="1.5" />
    </svg>
  )
}

const Row = ({ k, children }) => <div className="flex justify-between gap-3"><span className="text-gray-500">{k}</span><span className="text-gray-200 text-right">{children}</span></div>
const NoVal = ({ why }) => <span className="text-gray-500 cursor-help" title={`No data available. ${why || ''}`.trim()}>No data</span>

/** Right-hand detail of the selected node: metrics, top tools and models, children, links. */
export function TopologyDetail({ node, graph, win, onSelect, toolsLoaded, toolsOn }) {
  if (!node) return <div className="text-gray-500 text-xs font-mono" data-testid="topology-detail-empty">Select a node to see its details. <InfoTip label="About node details">Select a node (click it, or Tab to it and press Enter) to see its metrics, top tools and models, hand-offs and links.</InfoTip></div>
  const out = graph.edges.filter(e => e.from === node.id)
  const inn = graph.edges.filter(e => e.to === node.id)
  const label = id => (graph.nodes.find(x => x.id === id) || { label: id.split(':').slice(1).join(':') }).label
  const isSat = node.kind === 'tool' || node.kind === 'mcp'
  const agentKind = node.kind === 'main' || node.kind === 'type'
  const failedEdge = [...out, ...inn].find(e => e.failed > 0)
  const runIds = node.runIds
  const first = node.kind === 'type' ? (node.members[0] && node.members[0].root) : runIds[0]
  const lat = metricValue(node, 'latency')
  const tools = topEntries(node.tools, 6)
  const models = topEntries(node.models, 5)
  const errRate = node.tracked ? `${Math.round(node.errors / node.tracked * 1000) / 10}% of ${node.tracked} tracked calls` : ''
  return (
    <div className="space-y-2 text-xs font-mono" data-testid="topology-detail">
      <div>
        <div className="text-[10px] text-gray-500 tracking-wide">{KINDS[node.kind].tag}</div>
        <div className="text-sm font-bold text-white break-words">{node.label}</div>
        {node.derived ? <div className="text-[10px] text-amber-300">Grouped by model: the agent type is not recorded for these runs.</div> : null}
      </div>
      <div className="space-y-0.5">
        <Row k="Runs">{node.runs}</Row>
        <Row k={isSat ? 'Calls' : 'Requests'}>{isSat ? node.calls : node.requests}</Row>
        <Row k="Cost">{isSat ? <NoVal why="Tool calls carry no cost of their own; the cost sits on the agent that made them" /> : fmtUsd(node.cost)}</Row>
        <Row k="Tokens">{isSat ? <NoVal why="Tool calls carry no token count" /> : fmtTokens(node.tokens)}</Row>
        <Row k="Errors">{node.errors}{errRate ? <span className="text-gray-500"> ({errRate})</span> : node.kind === 'main' || node.kind === 'type' ? <span className="text-gray-500"> (rate not recorded)</span> : null}</Row>
        <Row k={`Latency (${latencyKind(node)})`}>{lat === null ? <NoVal why={node.kind === 'model' ? 'Per-model latency is not recorded' : 'No timed calls or runs'} /> : fmtMs(lat)}</Row>
        {node.live ? <Row k="State">● running now</Row> : null}
        {node.flagged ? <Row k="Flagged">⚑ {node.flagged}</Row> : null}
      </div>
      {agentKind ? (
        <div>
          <div className="text-gray-400">Top tools</div>
          {tools.length ? <ShowMore items={tools} limit={5} noun="tool" className="text-gray-300" render={t => <li key={t.name}>{t.name} ×{t.value}</li>} />
            : <div className="text-gray-500">{toolsOn ? (toolsLoaded ? <span className="cursor-help" title="No data available: no tool calls were recorded for the runs read">No data</span> : 'Reading tool calls…') : 'Tools are off: turn on Show tools to read them.'}</div>}
        </div>
      ) : null}
      {node.kind === 'mcp' && node.tools.size ? (
        <div><div className="text-gray-400">Tools of this server</div><ShowMore items={tools} limit={5} noun="tool" className="text-gray-300" render={t => <li key={t.name}>{t.name} ×{t.value}</li>} /></div>
      ) : null}
      {!isSat && node.kind !== 'model' ? (
        <div>
          <div className="text-gray-400">Top models</div>
          {models.length ? <ul className="text-gray-300">{models.map(m => <li key={m.name}>{m.name}: {m.v.requests} req, {fmtUsd(m.v.cost)}</li>)}</ul> : <div className="text-gray-500"><span className="cursor-help" title="No data available: no model recorded">No data</span></div>}
        </div>
      ) : null}
      {out.length || inn.length ? (
        <div>
          <div className="text-gray-400">Connections</div>
          <ShowMore items={[...out.map(e => ({ e, isOut: true })), ...inn.map(e => ({ e, isOut: false }))]} limit={5} noun="connection" className="space-y-0.5"
            render={({ e, isOut }) => (isOut
              ? <li key={e.id}><button type="button" className="text-left text-cyan-300 hover:underline" onClick={() => onSelect(e.to)}>→ {label(e.to)}</button> <span className="text-gray-400">{e.kind === 'delegation' ? 'delegates' : e.kind === 'tool' ? 'calls' : 'uses'} {edgeText(e)}</span></li>
              : <li key={e.id}><button type="button" className="text-left text-cyan-300 hover:underline" onClick={() => onSelect(e.from)}>← {label(e.from)}</button> <span className="text-gray-400">{edgeText(e)}</span></li>)} />
        </div>
      ) : null}
      {node.kind === 'type' && node.members.length ? (
        <div>
          <div className="text-gray-400">Subagent runs ({node.members.length}, costliest first)</div>
          <ShowMore items={node.members.slice(0, 8)} limit={5} noun="run" render={m => <li key={m.run_id}><Link to={runLink(m.root, 'agents')} className="text-cyan-300 hover:underline">{m.label.slice(0, 26)}</Link> <span className="text-gray-400">{fmtUsd(m.cost)}{m.status === 'failed' ? ' · failed' : ''}{m.running ? ' · running' : ''}</span></li>} />
        </div>
      ) : null}
      <div className="flex flex-col gap-1 pt-1 border-t border-white/10" data-testid="topology-links">
        {first ? <Link to={runLink(first)} className="text-cyan-300 hover:underline">Open the run →</Link> : <span className="text-gray-600">Open the run: no run for this node</span>}
        {first ? <Link to={runLink(first, 'agents')} className="text-cyan-300 hover:underline">Execution graph (agents and hand-offs) →</Link> : null}
        {first ? <Link to={runLink(first, 'trace')} className="text-cyan-300 hover:underline">Execution trace →</Link> : null}
        {first ? <Link to={scopeUrl('/runs/lineage', runScope(first))} className="text-cyan-300 hover:underline">Lineage of this run →</Link> : null}
        <Link to={scopeUrl('/runs/lineage', overallScope(win))} className="text-cyan-300 hover:underline">Overall lineage →</Link>
        {runIds.length > 1 ? <Link to={topologyUrl(runsScope(runIds.slice(0, MAX_SELECTED_RUNS), win))} className="text-cyan-300 hover:underline" data-testid="scope-to-runs">Topology of these {Math.min(MAX_SELECTED_RUNS, runIds.length)} run(s) →</Link> : null}
        <span className="text-gray-600" title="No data available: per-agent provenance is not recorded">Provenance →: No data</span>
        {runIds.length ? <Link to={idsUrl(runIds, win)} className="text-cyan-300 hover:underline">Open these {Math.min(50, runIds.length)} run(s) →</Link> : null}
        {runIds.length ? <Link to={scopeUrl('/runs/heatmap', runsScope(runIds.slice(0, MAX_SELECTED_RUNS), win))} className="text-cyan-300 hover:underline">Open in heatmap →</Link> : null}
      </div>
      <Guide answers={node.kind === 'model' ? 'Which agents use this model and what it costs.' : isSat ? 'Who calls this and how often, how slowly, how often it fails.' : 'What this agent does: whom it delegates to, which tools and models it uses, and what it costs.'}
        watch={isSat ? 'a high error share or a P95 far above its neighbours' : 'one node holding most of the cost, many failed hand-offs, or a long chain'}
        healthy={!failedEdge && !node.errors && !node.flagged}
        action={failedEdge ? { label: 'Open the runs with failed hand-offs', to: idsUrl(failedEdge.runIds, win) } : node.flagged || node.errors ? { label: 'Open the runs of this node', to: idsUrl(runIds, win) } : null} />
    </div>
  )
}

/** Keyboard-accessible alternative to the graph: every visible node as a table row. */
export function TopologyTable({ graph, metric, sel, onSelect }) {
  return (
    <div className="overflow-auto max-h-[560px] rounded border border-white/10" data-testid="topology-table">
      <table className="w-full text-xs font-mono">
        <caption className="sr-only">Topology nodes, largest first by the chosen metric</caption>
        <thead className="sticky top-0 bg-[#0b1220]"><tr className="text-left text-gray-500">
          {['Node', 'Kind', 'Runs', 'Requests / calls', 'Cost', 'Tokens', 'Errors', 'Latency', 'State'].map(h => <th key={h} scope="col" className="font-normal py-1.5 px-2">{h}</th>)}
        </tr></thead>
        <tbody>
          {graph.nodes.map(x => {
            const sat = x.kind === 'tool' || x.kind === 'mcp'
            const lat = metricValue(x, 'latency')
            return (
              <tr key={x.id} className={`border-t border-white/5 ${sel === x.id ? 'bg-cyan-500/10' : ''}`} data-metric-row={metric}>
                <td className="py-1 px-2"><button type="button" aria-pressed={sel === x.id} onClick={() => onSelect(sel === x.id ? '' : x.id)} className="text-cyan-300 hover:underline text-left">{x.label}</button></td>
                <td className="px-2 text-gray-400">{KINDS[x.kind].short}</td>
                <td className="px-2">{x.runs}</td>
                <td className="px-2">{sat ? x.calls : x.requests}</td>
                <td className="px-2">{sat ? '—' : fmtUsd(x.cost)}</td>
                <td className="px-2">{sat ? '—' : fmtMetric(x.tokens, 'tokens').replace(' tok', '')}</td>
                <td className="px-2">{x.errors}</td>
                <td className="px-2">{lat === null ? '—' : fmtMs(lat)}</td>
                <td className="px-2 text-gray-400">{[x.live ? 'live' : '', x.flagged ? `flagged ${x.flagged}` : ''].filter(Boolean).join(', ') || '—'}</td>
              </tr>
            )
          })}
        </tbody>
      </table>
      <div className="px-2 py-1 text-[10px] text-gray-500">"—" = No data available for that node kind.</div>
    </div>
  )
}
