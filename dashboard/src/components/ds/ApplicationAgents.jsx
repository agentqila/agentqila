import React, { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import DataTable from './DataTable'
import ScopedPipelineGraph from '../PipelineGraphCard'
import ConfirmDialog from './ConfirmDialog'
import { agentRows, agentsNote, fmtSpend, fmtWhen, REGISTER_EXPLAIN } from '../../ds/applicationsView'

const wsRun = (workspace, id) => `/w/${encodeURIComponent(workspace)}/runs/${encodeURIComponent(id)}`

// Agents under one application: registered (in its configuration) or discovered (seen in its runs, not registered).
// A workspace administrator registers a discovered agent; the server refuses anyone else.
export function AgentsTable({ data, canRegister, onRegister, busy }) {
  const rows = agentRows(data)
  const [confirm, setConfirm] = useState(null)
  const columns = [
    { key: 'agent', label: 'Agent', sortable: true, render: r => <span className="font-mono">{r.agent}</span> },
    { key: 'state', label: 'State', sortable: true, render: r => <span data-testid={`agent-state-${r.agent}`} className={`rounded px-1.5 py-0.5 text-xs ${r.state === 'registered' ? 'bg-emerald-500/15 text-emerald-200' : 'bg-amber-500/15 text-amber-200'}`}>{r.state === 'registered' ? 'Registered' : 'Discovered'}</span> },
    { key: 'owner', label: 'Owner', sortable: true },
    { key: 'shared', label: 'Also used by', sortable: true, align: 'right', render: r => r.shared ? `${r.shared} ${r.shared === 1 ? 'application' : 'applications'}` : '-' },
    { key: 'runs', label: 'Runs', sortable: true, align: 'right' },
    { key: 'requests', label: 'Requests', sortable: true, align: 'right' },
    { key: 'cost_usd', label: 'Spend', sortable: true, align: 'right', render: r => fmtSpend(r.cost_usd) },
    { key: 'act', label: 'Action', render: r => r.state === 'discovered'
      ? (canRegister ? <button type="button" className="rounded border border-cyan-400/40 px-2 py-0.5 text-xs text-cyan-300 disabled:opacity-40" disabled={busy} onClick={() => setConfirm(r.agent)}>Register</button> : <span className="text-xs text-gray-400">Admin registers</span>)
      : <span className="text-xs text-gray-500">-</span> },
  ]
  return <div className="space-y-2">
    <DataTable testid="application-agents" rowKey="id" columns={columns} rows={rows} defaultSort={{ key: 'runs', dir: 'desc' }}
      empty={{ title: 'No agents yet', body: agentsNote(data) }} />
    {rows.length ? <p className="text-xs text-gray-400">{agentsNote(data)}</p> : null}
    {confirm ? <ConfirmDialog title={`Register agent ${confirm}?`} body={REGISTER_EXPLAIN} confirmLabel="Register"
      onConfirm={() => onRegister(confirm)} onClose={() => setConfirm(null)} /> : null}
  </div>
}

export function RecentRuns({ data, workspace }) {
  const runs = data?.runs || []
  if (!runs.length) return <p className="text-xs text-gray-400" data-testid="application-runs-empty">No run is attributed to this application yet. Connect it and send its first request.</p>
  return <ul className="text-xs space-y-1" data-testid="application-runs">{runs.slice(0, 15).map(r => <li key={r.run_id} className="flex flex-wrap gap-3">
    <Link className="text-cyan-300 underline font-mono" to={wsRun(workspace, r.run_id)}>{String(r.run_id).slice(0, 8)}</Link>
    <span className="text-gray-300">{fmtWhen(r.attributed_at)}</span><span className="text-gray-400">{r.requests} requests</span><span className="text-gray-400">{fmtSpend(r.cost_usd)}</span>
  </li>)}</ul>
}

export default function ApplicationAgents({ base, applicationId, workspace, isAdmin, request }) {
  const [agents, setAgents] = useState(null)
  const [runs, setRuns] = useState(null)
  const [error, setError] = useState('')
  const [agentsError, setAgentsError] = useState('')
  const [runsError, setRunsError] = useState('')
  const [registerError, setRegisterError] = useState('')
  const [busy, setBusy] = useState(false)
  const [pipelineAgent, setPipelineAgent] = useState('')
  useEffect(() => {
    let live = true
    setAgents(null); setPipelineAgent(''); setRuns(null); setAgentsError(''); setRunsError(''); setRegisterError('')
    const fail = set => e => { if (live && e.name !== 'AbortError') set(e.message || 'The request failed') }
    request(`${base}/${applicationId}/agents`).then(d => { if (live) setAgents(d) }, fail(setAgentsError))
    request(`${base}/${applicationId}/runs`).then(d => { if (live) setRuns(d) }, fail(setRunsError))
    return () => { live = false }
  }, [base, applicationId])
  const register = async agent => {
    setBusy(true); setRegisterError('')
    try {
      await request(`${base}/${applicationId}/agents/${encodeURIComponent(agent)}/register`, 'POST')
      setAgents(await request(`${base}/${applicationId}/agents`))
    } catch (e) { if (e.name !== 'AbortError') setRegisterError(`Could not register ${agent}: ${e.message || 'the request failed'}`)
    } finally { setBusy(false) }
  }
  return <div className="space-y-3" data-testid="application-agents-section">
    {registerError ? <p role="alert" className="text-xs text-red-300" data-testid="agent-register-error">{registerError}</p> : null}
    <div className="space-y-2"><h5 className="text-sm font-bold">Agents</h5>
      <p className="text-xs text-gray-400">Registered agents are in this application's configuration. Discovered agents were seen in its runs but are not registered yet.</p>
      {agents ? <AgentsTable data={agents} canRegister={isAdmin} onRegister={register} busy={busy} /> : agentsError ? <p role="alert" className="text-xs text-red-300">Agents unavailable: {agentsError}</p> : <p className="text-xs text-gray-400">Loading agents...</p>}</div>
    {agents && agentRows(agents).length ? <div className="space-y-2" data-testid="application-agent-pipeline"><h5 className="text-sm font-bold">Agent pipeline</h5>
      <label className="text-xs text-gray-300">Show the pipeline of <select className="ml-1 rounded border border-white/20 bg-transparent px-1 py-0.5" value={pipelineAgent} onChange={e => setPipelineAgent(e.target.value)} data-testid="application-agent-pipeline-pick">
        <option value="">Choose an agent</option>{agentRows(agents).map(r => <option key={r.agent} value={r.agent} className="text-black">{r.agent}</option>)}</select></label>
      {pipelineAgent ? <ScopedPipelineGraph key={`${applicationId}/${pipelineAgent}`} kind="agent" testid="agent-pipeline" spec={{ base: `/api/w/${encodeURIComponent(workspace)}/agent-registry/${encodeURIComponent(pipelineAgent)}/pipeline`, params: { application: applicationId } }} load={u => request(u)} /> : null}</div> : null}
    <div className="space-y-2"><h5 className="text-sm font-bold">Recent runs</h5>
      {runs ? <RecentRuns data={runs} workspace={workspace} /> : runsError ? <p role="alert" className="text-xs text-red-300">Runs unavailable: {runsError}</p> : <p className="text-xs text-gray-400">Loading runs...</p>}</div>
  </div>
}
