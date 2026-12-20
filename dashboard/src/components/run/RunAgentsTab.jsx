import React, { useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import HandoffReport from '../HandoffReport'
import AgentMap from './AgentMap'
import DelegationPanel from './DelegationPanel'
import { arr, num, fmtUsd, runTabUrl, childLabel } from '../../runsShared'
import useTableFilter from '../ds/TableFilter'

function ProxyAgents({ agents, onPick }) {
  // The label depends on position (first = main), so it is fixed on the row before filtering.
  const labelled = useMemo(() => agents.map((a, i) => ({ a, label: i === 0 ? 'main' : childLabel(a) })), [agents])
  const f = useTableFilter(labelled, ['label', 'a.title', 'a.run_id'], { noun: 'agent' })
  return (
    <div className="glass-card p-4 overflow-x-auto">
      <h3 className="text-sm font-bold text-white mb-3">Agents seen by the proxy</h3>
      {!agents.length ? <div className="text-xs text-gray-500 font-mono">No agents recorded.</div> : (
        <>
        {f.bar ? <div className="mb-2">{f.bar}</div> : null}
        <table className="w-full text-xs font-mono">
          <thead>
            <tr className="text-gray-500 text-left border-b border-white/5">
              <th className="py-1 pr-3">Agent</th><th className="pr-3 text-right">Requests</th>
              <th className="pr-3 text-right">Cost</th><th className="pr-3 text-right">Cache misses</th><th className="text-right">Warnings</th>
            </tr>
          </thead>
          <tbody>
            {f.shown.map(({ a, label }) => (
              <tr key={a.run_id} onClick={() => onPick(a.run_id)} className="border-b border-white/5 text-gray-300 cursor-pointer hover:bg-white/5">
                <td className="py-1.5 pr-3 max-w-[24rem] truncate" title={a.title}>{label}</td>
                <td className="pr-3 text-right">{num(a.requests)}</td>
                <td className="pr-3 text-right">{fmtUsd(a.cost_usd)}</td>
                <td className="pr-3 text-right">{num(a.cache_misses)}</td>
                <td className="text-right">{num(a.warned) + num(a.blocked)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        </>
      )}
    </div>
  )
}

/* Map (GET /api/runs/{id}/agents, live) or the transcript's agent table and handoffs. */
export default function RunAgentsTab(props) {
  const [view, setView] = useState('map')
  const [figures, setFigures] = useState(null)
  const btn = (id, label) => (
    <button type="button" aria-pressed={view === id} onClick={() => setView(id)}
      className={`px-2.5 py-1 text-[11px] font-mono rounded ${view === id ? 'bg-white/10 text-cyan-300' : 'text-gray-400 hover:text-white'}`}>
      {label}
    </button>
  )
  return (
    <div className="space-y-3">
      <div className="flex gap-1" role="group" aria-label="agents view">{btn('map', 'Map')}{btn('handoffs', 'Table & handoffs')}</div>
      <DelegationPanel key={props.runId} runId={props.runId} onFigures={setFigures} />
      {view === 'map' ? <AgentMap key={props.runId} runId={props.runId} figures={figures} /> : <AgentsAndHandoffs {...props} />}
    </div>
  )
}

/* `handoffs` is the /api/runs/{id}/handoffs payload, fetched once by RunPage and shared with the trace tab (P13). */
function AgentsAndHandoffs({ runId, handoffs: d, error, onRetry }) {
  const navigate = useNavigate()
  // A child run shows its session's report: agent links go to the session root's trace.
  const traceRoot = (d && d.session_run_id) || runId
  const toTrace = (agentRunId) => navigate(runTabUrl(traceRoot, 'trace', { agent: agentRunId }))
  if (error) {
    return (
      <div className="text-xs text-red-400 font-mono">
        {error}{onRetry ? <> · <button onClick={onRetry} className="underline text-cyan-300">retry</button></> : null}
      </div>
    )
  }
  if (!d) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Analysing transcript…</div>
  return (
    <div className="space-y-4">
      {!d.transcript ? <div className="glass-card p-3 text-xs font-mono text-amber-300">{d.reason || 'No transcript for this run.'}</div> : null}
      {d.transcript && d.session_run_id ? (
        <div className="glass-card p-3 text-xs font-mono text-gray-400">
          This is a subagent run: showing its session's agents and handoffs ·{' '}
          <button onClick={() => navigate(runTabUrl(d.session_run_id, 'agents'))} className="underline text-cyan-300">open the top run</button>
        </div>
      ) : null}
      {d.truncated ? <div className="text-[11px] font-mono text-amber-300">Very large run: handoff notes on the Execution Trace tab may be incomplete.</div> : null}
      {!d.transcript ? <ProxyAgents agents={arr(d.proxy_agents)} onPick={toTrace} /> : null}
      {d.transcript && d.report ? <HandoffReport data={d.report} agentRuns={d.agent_runs} onAgentClick={toTrace} /> : null}
    </div>
  )
}
