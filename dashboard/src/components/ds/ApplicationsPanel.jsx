import React, { useEffect, useRef, useState } from 'react'
import { useLocation, useSearchParams, Link } from 'react-router-dom'
import { useStore } from '../../store'
import { parseWsPath } from '../../shell'
import { localWorkspacesOn } from '../../ds/workspaceMode'
import { apiFetch } from '../../api'
import EvaluationMetricPicker from './EvaluationMetricPicker'
import ApplicationUseList from './ApplicationUseList'
import DelegationsPanel from './DelegationsPanel'
import { delegationApi } from '../../workspaceApi'
import MonitorView from './MonitorView'
import ApplicationsOverview, { ProposalsBanner } from './ApplicationsOverview'
import ApplicationAgents from './ApplicationAgents'
import AgentRegistry from './AgentRegistry'
import { isWorkspaceAdmin, readBody, failureMessage } from '../../ds/applicationsView'
import { EnvironmentField, AgentIdField, EvaluationLimits } from './ApplicationFields'

async function transport(url, method = 'GET', body) {
  const response = await apiFetch(url, { method, ...(body ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}) })
  const { data } = await readBody(response)  // a gateway error page or an empty body is not JSON
  if (!response.ok) throw new Error(failureMessage(response.status, data))
  return data
}

// Copy-paste setup from the service (GET .../setup): server URL, workspace, variable names and per-framework lines.
// Secrets are never part of it; the client id is filled in only while a just-issued credential is on screen.
export function SetupInstructions({ url, request, clientId }) {
  const [setup, setSetup] = useState(null)
  const [error, setError] = useState('')
  const [framework, setFramework] = useState('python')
  const [agent, setAgent] = useState('')
  useEffect(() => {
    let live = true
    request(url).then(data => { if (live) { setSetup(data); setAgent(data.agents?.[0] || '') } }, e => { if (live && e.name !== 'AbortError') setError(e.message) })
    return () => { live = false }
  }, [url])
  if (error) return <p role="alert" className="text-red-300 text-xs">Setup instructions unavailable: {error}</p>
  if (!setup) return <p className="text-xs text-gray-400">Loading setup instructions...</p>
  const env = setup.environment.map(v => v.secret ? `${v.name}=<from your secret manager>   # ${v.note}` : `${v.name}=${v.name === 'CC_CLIENT_ID' && clientId ? clientId : v.value}${v.note ? `   # ${v.note}` : ''}`).join('\n')
  return <details open data-testid="setup-instructions"><summary className="text-cyan-300 cursor-pointer">Setup instructions</summary>
    <ol className="text-xs text-gray-300 list-decimal ml-4 space-y-1">
      <li>Set these variables in the deployment (never in code):<pre className="whitespace-pre-wrap">{env}</pre></li>
      {setup.snippets ? <>
        {!setup.embedded_permitted ? <li className="text-amber-300">This workspace does not yet permit the embedded runtime: an organization administrator sets runtime placement to "proxy or embedded". Until then the agent connects but every governed call is refused embedded_not_permitted.</li> : null}
        <li><label>Framework <select className="bg-gray-900 rounded p-1" value={framework} onChange={e => setFramework(e.target.value)}>{setup.frameworks.map(f => <option key={f.id} value={f.id}>{f.label}</option>)}</select></label>
          {setup.agents.length ? <label className="ml-2">Agent <select className="bg-gray-900 rounded p-1" value={agent} onChange={e => setAgent(e.target.value)}>{setup.agents.map(a => <option key={a} value={a}>{a}</option>)}</select></label> : <span className="ml-2 text-gray-400">No agent IDs saved: the runtime connects as the application. Add agent IDs above to track each agent.</span>}
          <pre className="whitespace-pre-wrap mt-1">{setup.snippets[framework]?.[agent] ?? ''}</pre></li>
        <li>Start the agent, then open the agent status page: Awaiting connection → Connected → First run captured.</li>
      </> : null}
      {setup.proxy ? <li>Proxy: {setup.proxy.token_exchange}; then send <code>{setup.proxy.header}</code>{setup.proxy.proxy_url ? ` to ${setup.proxy.proxy_url}` : ''}. {setup.proxy.note}</li> : null}
    </ol>
  </details>
}

// Applications live in a workspace. A local install with workspaces works like shared mode (the workspace comes from the
// URL). An older local install (no workspaces) has one workspace and no application registry: the server answers 404
// applications_need_shared_mode, so there local mode says so and never calls the routes.
export function NoWorkspace({ mode, workspaceUi = false }) {
  if (mode && mode !== 'shared' && !workspaceUi) return <section className="glass-card p-4 space-y-2" data-testid="applications-local-note">
    <h3 className="font-bold text-white">Applications need a shared install</h3>
    <p className="text-sm text-gray-400">This install runs in local mode: one workspace, no application registry, so there is nothing to register here. Applications, their credentials and their use lists appear when AgentQila runs in shared mode.</p>
    <p className="text-sm text-gray-400">To connect Claude Code, Codex or the SDK to this install, use <Link className="text-cyan-300 underline" to="/connect">Connect an agent</Link>.</p>
  </section>
  return <section className="glass-card p-4" data-testid="applications-no-workspace"><h3>Applications</h3><p>Select a workspace to register applications.</p></section>
}

export default function ApplicationsPanel({ workspace: workspaceProp } = {}) {
  const { pathname } = useLocation()
  const [query, setQuery] = useSearchParams()
  const role = useStore(state => state.user?.role)
  const installMode = useStore(state => state.catalogContext?.mode)
  const workspaces = useStore(state => state.workspaces)
  const user = useStore(state => state.user)
  const localUi = useStore(state => localWorkspacesOn(state.catalogContext))
  const workspace = workspaceProp || parseWsPath(pathname)?.ws  // a local install without workspaces has no such path: the page explains
  const base = workspace ? `/api/w/${encodeURIComponent(workspace)}/applications` : ''
  const context = useRef({ base, generation: 0 })
  if (context.current.base !== base) context.current = { base, generation: context.current.generation + 1 }
  const request = async (...args) => {
    const generation = context.current.generation
    const data = await transport(...args)
    if (generation !== context.current.generation) throw new DOMException('Application changed', 'AbortError')
    return data
  }
  useEffect(() => () => { context.current.generation++ }, [])
  const [apps, setApps] = useState([])
  const [catalog, setCatalog] = useState([])
  const [profiles, setProfiles] = useState([])
  const [profileLabels, setProfileLabels] = useState({})
  const [mode, setMode] = useState('both')
  const [setup, setSetup] = useState(null)
  const [agentId, setAgentId] = useState('')
  const [error, setError] = useState('')
  const [name, setName] = useState('')
  const [environment, setEnvironment] = useState('production')
  const [profile, setProfile] = useState('')
  const [selected, setSelected] = useState(null)
  const [config, setConfig] = useState('{}')
  const [agents, setAgents] = useState('{}')
  const [federation, setFederation] = useState('{"provider":"oidc","issuer":"","audience":"","match":""}')
  const [credential, setCredential] = useState(null)
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)
  const [defaults, setDefaults] = useState(null)
  const [defaultsText, setDefaultsText] = useState('{}')
  const [proposals, setProposals] = useState([])
  const [proposalsError, setProposalsError] = useState('')
  const [registry, setRegistry] = useState(null)
  const [appAgents, setAppAgents] = useState(null)
  const load = async () => { const data = await request(base); setApps(data.applications) }
  const proposalsUrl = workspace ? `/api/w/${encodeURIComponent(workspace)}/application-proposals` : ''
  const loadProposals = async () => { try { setProposals(((await request(proposalsUrl)) || {}).proposals || []); setProposalsError('') } catch (e) { if (e.name !== 'AbortError') setProposalsError(e.message || 'The request failed') } }
  const admin = isWorkspaceAdmin(user, workspaces, workspace)
  const decide = async (name, action, notice) => {
    const out = await request(`${proposalsUrl}/${encodeURIComponent(name)}/${action}`, 'POST')
    await Promise.all([load(), loadProposals()])
    setNotice(notice)
    return out
  }
  useEffect(() => {
    let live = true
    setSelected(null); setCredential(null); setApps([]); setCatalog([]); setError(''); setDefaults(null)
    setSetup(null); setBusy(false); setProfile(''); setProfiles([]); setRegistry(null); setProposals([]); setProposalsError('')
    if (base) request(`/api/w/${encodeURIComponent(workspace)}/agent-registry`).then(d => { if (live) setRegistry(d) }, () => {})  // only fills the Agent ID dropdown
    if (base) loadProposals()
    if (base) request(base).then(data => { if (live) {
      setApps(data.applications); setCatalog(data.metric_catalog || []); setProfiles(data.client_profiles || []); setProfileLabels(data.client_profile_labels || {})
      const resumed = data.applications.find(app => app.application_id === query.get('application'))
      if (resumed) { setSelected(resumed); setConfig(JSON.stringify(resumed.config, null, 2)); setAgents(JSON.stringify(resumed.agents, null, 2)) }
    } }, e => { if (live) setError(e.message) })
    return () => { live = false }
  }, [base])
  useEffect(() => {
    let live = true
    setSetup(null); setAppAgents(null)
    if (selected) request(`${base}/${selected.application_id}/agents`).then(d => { if (live) setAppAgents(d) }, () => {})
    if (selected) request(`${base}/${selected.application_id}`).then(data => { if (live) setSetup(data) }, error => { if (live) setError(error.message) })
    return () => { live = false }
  }, [base, selected?.application_id, selected?.version])
  const act = async fn => {
    setBusy(true); setError(''); setNotice(''); setCredential(null)
    try { await fn(); await load() } catch (e) { if (context.current.base === base && e.name !== 'AbortError') setError(e.message) } finally { if (context.current.base === base) setBusy(false) }
  }
  const choose = app => { context.current.generation++; setSelected(app); setConfig(JSON.stringify(app.config, null, 2)); setAgents(JSON.stringify(app.agents, null, 2)); setCredential(null); setNotice(''); setQuery(previous => { previous.set('application', app.application_id); return previous }, { replace: true }) }
  const field = 'rounded border border-white/20 bg-transparent px-2 py-1 text-sm text-gray-200'
  const button = 'rounded border border-cyan-400/40 px-3 py-1 text-sm text-cyan-300 disabled:opacity-40'
  if (!workspace) return <NoWorkspace mode={installMode} workspaceUi={localUi} />
  return <section className="glass-card p-4 space-y-3" data-testid="applications-panel">
    <h3 className="font-bold text-white">Applications in this workspace</h3>
    {localUi ? <p className="text-xs text-gray-400" data-testid="applications-local-boundary">Local install: workspaces organize and budget your work. They are not a security boundary, so one administrator sees every workspace.</p> : null}
    <p className="text-sm text-gray-400">Register each application and environment separately. Connect its existing cloud identity, or issue a client credential. Workspace administrators can make changes.</p>
    <p className="text-sm text-gray-400">Setup: register → grant resource access → connect identity → configure evaluation → check a run. Registration and saved selections resume from this application link.</p>
    {error ? <p role="alert" className="text-red-300">{error}</p> : null}
    {notice ? <p role="status" className="text-cyan-300">{notice}</p> : null}
    {proposalsError ? <p role="alert" className="text-red-300 text-sm" data-testid="proposals-error">Could not read the proposals: {proposalsError} <button type="button" className="underline text-cyan-300" onClick={loadProposals}>Retry</button></p> : null}
    <ProposalsBanner proposals={proposals} canAct={admin} busy={busy}
      onApprove={async name => { const app = await decide(name, 'approve', 'Application registered from the proposal. Grant resource access and connect its identity below.'); choose(app) }}
      onDismiss={name => decide(name, 'dismiss', 'Proposal dismissed.')} />
    <ApplicationsOverview apps={apps} onOpen={choose} selectedId={selected?.application_id} />
    <AgentRegistry key={`${workspace}/agent-registry`} workspace={workspace} apps={apps} isAdmin={admin} request={request} />
    <details><summary className="text-cyan-300 cursor-pointer">Workspace evaluation defaults</summary>
      <p className="text-xs text-gray-400">Applications and agents inherit these settings. Sampling and spending limits can only be lowered; disabled evaluation cannot be re-enabled by a child. Thresholds use normalized higher-is-better scores.</p>
      <button className={button} disabled={busy} onClick={() => act(async () => { const data = await request(`/api/w/${encodeURIComponent(workspace)}/application-defaults`); setDefaults(data); setDefaultsText(JSON.stringify(data.config, null, 2)) })}>Load workspace defaults</button>
      {defaults ? <><EvaluationMetricPicker catalog={catalog} value={defaultsText} onChange={setDefaultsText} label="Workspace metrics" /><EvaluationLimits label="Workspace evaluation limits" value={defaultsText} onChange={setDefaultsText} />
        <details><summary className="text-xs text-gray-400">Advanced: raw defaults JSON</summary><textarea aria-label="Workspace evaluation defaults" className={`${field} w-full font-mono`} rows={5} value={defaultsText} onChange={e => setDefaultsText(e.target.value)} /></details>
        <button className={button} disabled={busy} onClick={() => act(async () => { const data = await request(`/api/w/${encodeURIComponent(workspace)}/application-defaults`, 'PUT', { expected_version: defaults.version, config: JSON.parse(defaultsText) }); setDefaults(data); setNotice('Workspace defaults saved.') })}>Save workspace defaults</button></> : null}
    </details>
    <form className="flex flex-wrap gap-2" onSubmit={e => { e.preventDefault(); act(async () => { const app = await request(base, 'POST', { name, environment, client_profile: profile, integration_mode: mode }); choose(app); setName(''); setNotice('Application registered. Configure resource access and identity below.') }) }}>
      <label>Name <input required maxLength={128} className={field} value={name} onChange={e => setName(e.target.value)} /></label>
      <EnvironmentField value={environment} onChange={setEnvironment} apps={apps} />
      <label>Connection profile <select required className={field} value={profile} onChange={event => setProfile(event.target.value)}><option value="">Choose a profile</option>{profiles.map(id => <option key={id} value={id}>{profileLabels[id] ? `${profileLabels[id]} (${id})` : id}</option>)}</select></label>
      <label>Connection method <select className={field} value={mode} onChange={event => { const m = event.target.value; setMode(m); if (m === 'embedded' && !profile && profiles.includes('embedded_sdk')) setProfile('embedded_sdk') }}><option value="proxy">Proxy</option><option value="embedded">Embedded SDK</option><option value="both">Proxy and embedded</option></select></label>
      <button disabled={busy} className={button}>Register application</button>
    </form>
    <p className="text-xs text-gray-400">Connection profile: the installation's client profile whose tool and limit rules this application runs under (only installed profiles are listed). An application that connects with the SDK uses the built-in "Embedded SDK" profile (embedded_sdk): client-neutral, without the Claude Code or Codex tool rules. An embedded application also needs the workspace's runtime placement set to "proxy or embedded" by an organization administrator.</p>
    {selected ? <div className="space-y-3 border-t border-white/10 pt-3">
      <h4 className="text-white">{selected.name} / {selected.environment}</h4>
      <p className="text-xs text-gray-400">Connection method: {selected.integration_mode || 'both'}. Profiles currently have installation scope; a framework name is not an application identity.</p>
      <p className="text-xs text-gray-400">The connection method records your intended setup. Workspace runtime policy must also permit that placement.</p>
      <ApplicationAgents key={`${selected.application_id}/agents`} base={base} applicationId={selected.application_id} workspace={workspace} isAdmin={admin} request={request} />
      <details data-testid="application-monitor-tab"><summary className="text-cyan-300 cursor-pointer">Monitor</summary><MonitorView key={selected.application_id} level="application" id={selected.application_id} ws={workspace} compact /></details>
      {selected.integration_mode !== 'embedded' ? <details><summary className="text-cyan-300 cursor-pointer">Proxy setup</summary><p className="text-sm text-gray-400">Use your configured proxy endpoint. Exchange the application credential at /oauth/token, or use workload federation, then send the resulting workspace token in X-CC-Token. Keep provider credentials in their existing configured location. Interactive Claude and Codex user sessions can continue using their own user identities.</p></details> : null}
      <div className="space-y-2"><h5 className="text-sm font-bold">Resource access and setup checks</h5>
        {setup ? <ul className="text-xs text-gray-300">{Object.entries(setup.setup_checks || {}).map(([check, status]) => <li key={check}>{check.replaceAll('_', ' ')}: {status.replaceAll('_', ' ')}</li>)}</ul> : error ? null : <p className="text-xs text-gray-400">Loading setup checks...</p>}
        {role === 'admin' ? <button className={button} disabled={busy || selected.status !== 'active'} onClick={() => act(async () => { await request(`/api/account/workspaces/${encodeURIComponent(workspace)}/applications/${selected.application_id}/runs-access`, 'POST'); setSetup(await request(`${base}/${selected.application_id}`)); setNotice('Explicit read access to the workspace run namespace granted.') })}>Grant read access to workspace runs</button> : <p className="text-xs text-gray-400">An organization administrator must grant the application's resource access.</p>}
        <Link className="text-xs text-cyan-300 underline" to={`/account/workspaces/${encodeURIComponent(workspace)}`}>Workspace administration and privacy setup</Link>
      </div>
      <DelegationsPanel key={`${selected.application_id}/owners`} title="Application owners" testid="application-owners" scopeKind="application"
        scopeId={selected.application_id} list={() => delegationApi.application(selected.application_id)} base="/api/account/delegations" />
      <ApplicationUseList key={`${selected.application_id}/use-list`} url={`${base}/${selected.application_id}/use-list`} request={request} disabled={selected.status !== 'active'} />
      <EvaluationMetricPicker catalog={catalog} value={config} onChange={setConfig} inheritedConfig={setup?.workspace_defaults?.config} label="Application metrics" />
      <AgentIdField value={agentId} onChange={setAgentId} registry={registry} appAgents={appAgents} configured={(() => { try { return JSON.parse(agents) } catch { return null } })()} />
      <button className={button} disabled={busy || !/^[A-Za-z0-9_.-]{1,64}$/.test(agentId)} onClick={() => { try { const current = JSON.parse(agents); if (!current || Array.isArray(current) || typeof current !== 'object') throw new Error('Agent settings must be an object'); setAgents(JSON.stringify({ ...current, [agentId]: current[agentId] || {} }, null, 2)); setNotice('Agent added to this draft. Save configuration before connecting it.') } catch (error) { setError(error.message) } }}>Add agent to configuration</button>
      <Link className="text-cyan-300 underline text-sm ml-3" to={`/w/${encodeURIComponent(workspace)}/agents`}>Open agent status dashboard</Link>
      {/^[A-Za-z0-9_.-]{1,64}$/.test(agentId) ? (() => {
        try {
          const parsed = JSON.parse(agents)
          if (!parsed || Array.isArray(parsed) || typeof parsed !== 'object') return null
          const inherited = { ...(setup?.workspace_defaults?.config?.evaluation?.metrics || {}) }
          for (const [id, setting] of Object.entries(JSON.parse(config).evaluation?.metrics || {})) inherited[id] = { threshold: Math.max(inherited[id]?.threshold ?? 0, setting.threshold ?? .5) }
          return <EvaluationMetricPicker key={`${selected.application_id}/${agentId}`} catalog={catalog} inheritedConfig={{ evaluation: { metrics: inherited } }} label={`Metrics for agent ${agentId}`} value={JSON.stringify(parsed[agentId] || {})} onChange={value => setAgents(JSON.stringify({ ...parsed, [agentId]: JSON.parse(value) }, null, 2))} />
        } catch { return <p>Fix the agent settings JSON to select agent metrics.</p> }
      })() : null}
      <p className="text-xs text-gray-400">Application: {selected.application_id} · Identity: {selected.principal_id}</p>
      <EvaluationLimits label="Application evaluation limits" value={config} onChange={setConfig} />
      <details><summary className="text-xs text-gray-400">Advanced: raw settings JSON</summary>
        <label className="block text-sm text-gray-300">Application evaluation settings
          <textarea className={`${field} block w-full font-mono`} rows={5} value={config} onChange={e => setConfig(e.target.value)} />
        </label>
        <label className="block text-sm text-gray-300">Agent settings by stable agent ID
          <textarea className={`${field} block w-full font-mono`} rows={5} value={agents} onChange={e => setAgents(e.target.value)} />
        </label>
      </details>
      <p className="text-xs text-gray-400">Evaluate recorded evidence with Python rt.evaluate(...) or Node rt.evaluate(...). The service applies these saved metrics, thresholds, sampling and spending limits. Saving alone does not submit a run.</p>
      <details><summary className="text-cyan-300 cursor-pointer">Configuration example</summary><pre className="text-xs whitespace-pre-wrap text-gray-300">{JSON.stringify({ evaluation: { enabled: true, sample_rate: 0.1, budget_usd: 5, metrics: { task_completion: { threshold: 0.8 } } } }, null, 2)}</pre><p className="text-xs text-gray-400">For agent settings, wrap this object under an agent ID, for example {`{"researcher": {...}}`}.</p></details>
      <button className={button} disabled={busy} onClick={() => act(async () => { const data = await request(`${base}/${selected.application_id}`); setSetup(data); setNotice(data.recent_runs.length ? `Observed: ${data.recent_runs.length} attributed runs; latest captured configuration version ${data.recent_runs[0].config_version}, current application version ${data.version}. This proves run attribution; other checks are listed separately.` : 'No attributed run yet. Connect the application and send its first request.') })}>Refresh setup checks</button>
      <div className="flex gap-2"><button className={button} disabled={busy} onClick={() => act(async () => { const app = await request(`${base}/${selected.application_id}`, 'PATCH', { expected_version: selected.version, config: JSON.parse(config), agents: JSON.parse(agents) }); choose(app); setNotice('Configuration saved.') })}>Save configuration</button>
        <button className={button} disabled={busy} onClick={() => act(async () => { const app = await request(`${base}/${selected.application_id}`, 'PATCH', { expected_version: selected.version, status: selected.status === 'active' ? 'disabled' : 'active' }); choose(app); setNotice('Application status updated.') })}>{selected.status === 'active' ? 'Disable application' : 'Enable application'}</button></div>
      <details><summary className="text-cyan-300 cursor-pointer">Connect a cloud identity (preferred)</summary>
        <p className="text-sm text-gray-400">Use an AWS IAM role mapping or an OIDC issuer, audience and subject. Trust must also be configured in the workload environment.</p>
        {(() => {
          let mapping
          try { mapping = JSON.parse(federation) } catch { return null }
          const change = (key, value) => setFederation(JSON.stringify({ ...mapping, [key]: value }, null, 2))
          return <div className="flex flex-wrap gap-2"><label>Identity type <select className={field} value={mapping.provider} onChange={event => setFederation(JSON.stringify(event.target.value === 'aws_iam' ? { provider: 'aws_iam', match: '' } : { provider: 'oidc', issuer: '', audience: '', match: '' }, null, 2))}><option value="oidc">OIDC / Entra workload identity</option><option value="aws_iam">AWS IAM role</option></select></label>
            {(mapping.provider === 'aws_iam' ? [['match', 'IAM role ARN']] : [['issuer', 'Issuer URL'], ['audience', 'Audience'], ['match', 'Exact subject']]).map(([key, label]) => <label key={key}>{label}<input className={field} value={mapping[key] || ''} onChange={event => change(key, event.target.value)} /></label>)}</div>
        })()}
        <details><summary className="text-xs text-gray-400">Advanced mapping JSON</summary><textarea aria-label="Federation mapping" className={`${field} w-full font-mono`} rows={5} value={federation} onChange={e => setFederation(e.target.value)} /></details>
        <button className={button} disabled={busy || selected.status !== 'active'} onClick={() => act(async () => { await request(`${base}/${selected.application_id}/federation`, 'POST', JSON.parse(federation)); setNotice('Identity mapping created. Use the existing workload token exchange; verify a request before deploying.') })}>Connect identity</button>
      </details>
      <details><summary className="text-cyan-300 cursor-pointer">Issue a client credential (fallback)</summary>
        <p className="text-sm text-gray-400">The secret appears once. Store it in your deployment secret manager. Existing credentials remain active until revoked in Account → Identity.</p>
        <button className={button} disabled={busy || selected.status !== 'active'} onClick={() => act(async () => setCredential(await request(`${base}/${selected.application_id}/credentials`, 'POST')))}>Issue credential</button>
      </details>
      {credential ? <div role="status"><p className="text-amber-300">Save this secret now. It will not be shown again. Put it in your secret manager as CC_CLIENT_SECRET; set CC_CLIENT_ID={credential.client_id} and CC_WORKSPACE={workspace} beside it.</p><pre className="text-sm whitespace-pre-wrap text-gray-200">{JSON.stringify({ ...credential, workspace }, null, 2)}</pre><button className={button} onClick={() => setCredential(null)}>Hide credential</button></div> : null}
      <SetupInstructions key={`${selected.application_id}/${selected.version}`} url={`${base}/${selected.application_id}/setup`} request={request} clientId={credential?.client_id} />
    </div> : null}
  </section>
}
