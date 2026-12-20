import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import DataTable from './DataTable'
import useLoad from './useLoad'
import { wsApi } from '../../workspaceApi'
import { pollWhileVisible } from '../../ds/polling'
import { useStore } from '../../store'
import { isWorkspaceAdmin } from '../../ds/applicationsView'
import { awaitingApproval, stageOf, proposalOnlyRows } from '../../ds/agentProposals'
import AgentProposalsBanner from './AgentProposalsBanner'
import AgentAutoRegisterSwitch from './AgentAutoRegisterSwitch'
import ObservedOnlyBadge from './ObservedOnlyBadge'

const names = { connected: 'Connected', delayed: 'Heartbeat delayed', not_seen_recently: 'Not seen recently', unknown: 'Unknown (no heartbeat)' }
// What to do next for each stage code the service (cc-embed agent_presence onboarding) returns.
const nextSteps = {
  enable_application: 'Enable the application under Connect → Applications.',
  send_proxied_request: 'Send one request through the proxy with the application token in X-CC-Token.',
  permit_embedded_placement: 'An organization administrator sets this workspace\'s runtime placement to "proxy or embedded" (Account → Workspaces → Runtime).',
  start_runtime_and_connect: 'Start the agent with the setup snippet; it must call rt.connect(agent=...).',
  call_connect: 'Runs arrive but no heartbeat: call rt.connect(agent=...) once at start-up.',
  run_first_execution: 'Run one task through the agent; the first attributed run appears here.',
  capture_tool_calls: 'No tool call recorded yet: attach the framework integration or call rt.tool_call before each tool.',
  record_evaluation: 'No evaluation recorded yet: call rt.record_evaluation(...) or rt.evaluate(...) for a run.',
  check_runtime: 'Check the process is running and can reach the server; heartbeats are every 30 s.',
  awaiting_approval: 'A workspace administrator approves this agent ID (Pending agents, above); it connects after that.',
}

const relative = seconds => {
  if (seconds < 90) return 'just now'
  if (seconds < 5400) return `${Math.round(seconds / 60)} min ago`
  if (seconds < 129600) return `${Math.round(seconds / 3600)} h ago`
  return `${Math.round(seconds / 86400)} days ago`
}
const proxyActivity = a => <div data-testid="proxy-activity"><p className="text-xs text-gray-400">{a.label}</p>{a.evidence?.last_request_age_s != null ? <p className="text-xs text-gray-400">Last proxied request {relative(a.evidence.last_request_age_s)}</p> : null}<p className="text-xs text-gray-400">{a.evidence?.runs_24h ?? 0} runs, {a.evidence?.requests_24h ?? 0} requests in 24 h</p></div>

export default function AgentStatusPanel({ workspace, department }) {
  const [{ data, loading, error }, reload] = useLoad(() => wsApi.agentStatus(workspace), [workspace])
  const [application, setApplication] = useState('')
  const [environment, setEnvironment] = useState('')
  const [{ data: proposalData }, reloadProposals] = useLoad(() => wsApi.agentProposals(workspace).catch(() => null), [workspace])  // a workspace without the feature answers nothing: no panel
  const user = useStore(state => state.user)
  const workspaces = useStore(state => state.workspaces)
  const admin = isWorkspaceAdmin(user, workspaces, workspace)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [decideError, setDecideError] = useState('')
  const proposals = proposalData?.proposals || []
  const awaiting = awaitingApproval(proposals)
  const decide = async (p, kind) => {
    setBusy(true); setDecideError(''); setNotice('')
    try {
      await (kind === 'approve' ? wsApi.approveAgentProposal : wsApi.dismissAgentProposal)(workspace, p.application_id, p.agent)
      setNotice(kind === 'approve' ? `${p.agent} approved. It connects the next time it starts or retries.` : `${p.agent} dismissed.`)
      await Promise.all([reloadProposals(), reload()])
    } catch (e) { setDecideError(e.message || 'The request failed') } finally { setBusy(false) }
  }
  const setAuto = async value => {
    setBusy(true); setDecideError(''); setNotice('')
    try {
      await wsApi.setAgentAutoRegister(workspace, value)
      setNotice(value ? 'Auto-registration is on.' : 'Auto-registration is off.')
      await reloadProposals()
    } catch (e) { setDecideError(e.message || 'The request failed') } finally { setBusy(false) }
  }
  useEffect(() => pollWhileVisible(() => { reload(); reloadProposals() }, 15000, { immediate: false }), [reload, reloadProposals])  // paused while the tab is hidden; useLoad shares an identical read in flight
  const statusRows = data?.agents || []
  const envOf = id => (statusRows.find(r => r.application_id === id) || {}).environment
  const all = [...statusRows, ...proposalOnlyRows(proposals, statusRows, envOf)]
  const rows = all.filter(row => (!application || row.application_id === application) && (!environment || row.environment === environment))
  const appLink = row => `/w/${encodeURIComponent(workspace)}/connect/applications?application=${encodeURIComponent(row.application_id)}`
  const columns = [
    { key: 'agent_id', label: 'Agent / runtime', render: row => <div><Link className="text-cyan-300 underline" to={appLink(row)}>{row.agent_id || 'Application runtime'}</Link> <ObservedOnlyBadge of={row} />{!row.registered ? (row.proxy_activity ? <p className="text-xs text-gray-400">Seen through the proxy</p> : <p className="text-xs text-amber-300">Removed from configuration</p>) : null}</div> },
    { key: 'application_name', label: 'Application', sortable: true, render: row => <div>{row.application_name}<p className="text-xs text-gray-400">{row.environment} · {row.integration_mode}</p></div> },
    { key: 'onboarding', label: 'Onboarding', render: row => { const stage = stageOf(row, awaiting); return stage ? <div data-testid="onboarding-stage">{stage.label}{stage.next_step ? <p className="text-xs text-amber-300">{nextSteps[stage.next_step] || stage.next_step}</p> : null}{stage.evidence ? <p className="text-xs text-gray-400">Evidence: {stage.evidence.heartbeat ? 'heartbeat' : 'no heartbeat'} · {stage.evidence.runs} runs · {stage.evidence.tool_events} tool events · {stage.evidence.evaluations} evaluations</p> : null}{row.integration_mode === 'proxy' ? <p className="text-xs text-gray-400">Proxy traffic shows activity, not that an agent is online.</p> : null}</div> : <span className="text-xs text-gray-400">Not reported</span> } },
    { key: 'connection', label: 'Connection', render: row => <div>{row.connection === 'unknown' && row.integration_mode === 'proxy' ? 'Not measured for proxied agents' : names[row.connection]}<p className="text-xs text-gray-400">{row.application_status !== 'active' ? 'Application disabled · ' : ''}{row.last_seen ? `Last seen ${new Date(row.last_seen).toLocaleString()}` : 'No SDK heartbeat received'}</p><p className="text-xs text-gray-400">{row.instance_count} observed instances{row.sdk_version ? ` · SDK ${row.sdk_version}` : ''}</p>{row.proxy_activity ? proxyActivity(row.proxy_activity) : null}</div> },
    { key: 'configuration', label: 'Configuration retrieved', render: row => {
      return <div>{row.connected_instances ? `${row.current_instances}/${row.connected_instances} connected instances current` : 'Unknown'}<p className="text-xs text-gray-400">Expected application v{row.expected_config_version}, workspace v{row.expected_workspace_config_version}</p><p className="text-xs text-gray-400">Retrieval does not prove application by customer code.</p></div>
    } },
    { key: 'evaluation', label: 'Evaluation configuration', render: row => <div>{row.evaluation.enabled === false ? 'Off' : row.evaluation.enabled === true ? 'On' : 'Not explicitly enabled'}<p className="text-xs text-gray-400">{Object.keys(row.evaluation.metrics || {}).join(', ') || 'No metrics configured'} · results require captured evidence</p>{row.policy_inheritance?.department?.department_id ? <p className="text-xs text-gray-400" data-testid="policy-inheritance">{(() => { const d = row.policy_inheritance.department; const required = Object.entries(d.policy?.requirements?.metrics || {}).map(([id, m]) => `${id} ≥ ${m.threshold}`).join(', '); return `Inherited: department ${department || d.department_id} policy v${d.policy_version}${required ? ` (requires ${required})` : ''} → workspace defaults v${row.policy_inheritance.workspace_config_version} → application → agent` })()}</p> : null}</div> },
    { key: 'instances', label: 'Runtime telemetry', render: row => <details><summary className="text-cyan-300 cursor-pointer">Instances and SDK health</summary>{row.instances.length ? row.instances.map(instance => <div key={instance.instance_id} className="text-xs border-t border-white/10 py-2"><p className="break-all">{instance.instance_id} · {instance.sdk_version} · {names[instance.connection]}</p><p>Last heartbeat: {new Date(instance.last_seen).toLocaleString()}</p><p>Retrieved app v{instance.config_version}, workspace v{instance.workspace_config_version}</p><p>Open budgeted calls: {instance.health.open_calls ?? 'unknown'} · queued records: {instance.health.queued_records ?? 'unknown'} · retry batches: {instance.health.retry_batches ?? 'unknown'}</p><p>Records uploaded: {instance.health.records_uploaded ?? 'unknown'} · dropped: {instance.health.records_dropped ?? 'unknown'}</p></div>) : <p className="text-xs">No health evidence received.</p>}{row.instances_truncated ? <p>Additional instances are omitted.</p> : null}</details> },
    { key: 'runs', label: 'Execution evidence', render: row => row.latest_application_run_id ? <Link className="text-cyan-300 underline text-xs" to={`/w/${encodeURIComponent(workspace)}/runs/${encodeURIComponent(row.latest_application_run_id)}`}>Latest application run</Link> : <span className="text-xs text-gray-400">No attributed application run</span> },
  ]
  return <section className="glass-card p-4 space-y-3" data-testid="agent-status-dashboard">
    <h2 className="font-bold text-white">Deployed agents and application runtimes</h2>
    {decideError ? <p role="alert" className="text-red-300 text-sm" data-testid="agent-proposals-error">{decideError}</p> : null}
    {notice ? <p role="status" className="text-cyan-300 text-sm">{notice}</p> : null}
    {proposalData ? <AgentAutoRegisterSwitch enabled={proposalData.auto_register} canAct={admin} busy={busy} onChange={setAuto} /> : null}
    <AgentProposalsBanner proposals={proposals} canAct={admin} busy={busy} onApprove={p => decide(p, 'approve')} onDismiss={p => decide(p, 'dismiss')} />
    {department ? <p className="text-xs text-gray-400">Owning department: {department}. This view is limited to the current workspace.</p> : null}
    <p className="text-sm text-gray-400">Heartbeats prove recent SDK contact. They do not prove successful execution or that an idle agent is running work. Proxy activity and A2A registration do not establish embedded presence. Proxied agents show their last proxied request, never an online state.</p>
    <p className="text-xs text-gray-400">{data ? `SDK heartbeat interval: ${data.heartbeat_interval_s}s. Connected: seen within ${data.connected_within_s}s; delayed: within ${data.delayed_within_s}s; otherwise not seen recently.` : 'Connection thresholds are provided by the service.'} Counters describe the shared runtime, are self-reported, and are last-known values. Run links show application evidence, not proof that a particular named agent executed.</p>
    <div className="flex flex-wrap gap-3 text-sm"><label>Application <select className="bg-gray-900 rounded p-1" value={application} onChange={event => setApplication(event.target.value)}><option value="">All applications</option>{[...new Map(all.map(row => [row.application_id, row])).values()].map(row => <option key={row.application_id} value={row.application_id}>{row.application_name} / {row.environment}</option>)}</select></label><label>Environment <select className="bg-gray-900 rounded p-1" value={environment} onChange={event => setEnvironment(event.target.value)}><option value="">All environments</option>{[...new Set(all.map(row => row.environment))].map(value => <option key={value}>{value}</option>)}</select></label><button className="text-cyan-300 underline" onClick={reload}>Refresh status</button></div>
    {data ? <p className="text-xs text-gray-400">Status checked {new Date(data.server_time * 1000).toLocaleTimeString()}. Refreshes every 15 seconds.</p> : null}
    {data?.truncated ? <p className="text-amber-300 text-xs">This view reached its result limit; some agents or instances are omitted.</p> : null}
    <DataTable columns={columns} rows={rows} rowKey={row => `${row.application_id}/${row.agent_id || ''}`} loading={loading} error={error} search={{ placeholder: 'Search agents or applications', fields: ['agent_id', 'application_name', 'environment'] }} empty={{ title: 'No application agents registered', body: 'Register an application under Connect → Applications, add stable agent IDs, and call the SDK connect method.' }} />
  </section>
}
