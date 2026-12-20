import { useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import { useParams } from 'react-router-dom'
import DetailPage from '../../components/ds/DetailPage'
import DataTable from '../../components/ds/DataTable'
import CreateDialog from '../../components/ds/CreateDialog'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import StatusBadge from '../../components/ds/StatusBadge'
import Modal from '../../components/ds/Modal'
import useLoad from '../../components/ds/useLoad'
import useScopedList from '../../components/ds/useScopedList'
import { RowChips, RowScopeFilters, useScopeFilter } from '../../components/ds/ScopeFilters'
import { filterActive, rowSortText } from '../../ds/scopeFilter'
import { BTN, day } from '../workspace/panels'
import { countOutcome, policyLine, registrationFor, toolKeyValid } from '../../ds/toolAccess'
import { CREDENTIAL_MODES, EXCHANGE_STYLES, REFUSAL_WORDS, REF_HINT, assetOptions, isExchange, endpointError, headerError, probeOk, probeText, refError, reviewModel, reviewSummary,
  serverBody, serverRows, ttlError } from '../../ds/mcpGateway'
import { isScopeChange } from '../../api'
import { accountApi, r1Api, replicasMessage } from '../../workspaceApi'
import { AccountGate } from './common'
import Alert from '../../components/ds/Alert'

// Account › Tools (slice 2 spec 7.2): the tool registry (register, unregister), 7-day access counts with the most-seen
// unregistered tools, and the org policy for unregistered tools. The tab is in the URL (/account/tools/:tab).

const TABS = [['registry', 'Tool directory'], ['access', 'Access'], ['policy', 'Policy'], ['mcp', 'MCP gateway']]
const KIND = { tool: 'tool', mcp_server: 'MCP server' }
const DONE = 'Withheld on all proxies'
const LINK_BTN = 'text-[11px] font-mono text-cyan-300 hover:text-cyan-200'

function Status({ text }) {
  return text ? <p className="text-xs text-emerald-300" role="status" data-testid="action-status">{text}</p> : null
}

function when(iso) {
  return iso ? String(iso).slice(0, 16).replace('T', ' ') : '—'
}

// The schemas a tool can be registered in, as "catalog › schema".
function schemaOptions(nodes) {
  const catalogs = new Map((nodes || []).filter(n => n.kind === 'catalog').map(c => [c.id, c.name]))
  return (nodes || []).filter(n => catalogs.has(n.parent))
    .map(n => ({ value: n.id, label: `${catalogs.get(n.parent)} › ${n.name}` }))
    .sort((a, b) => a.label.localeCompare(b.label))
}

// A write's answer in words: a write that withdrew access waited for the proxies (spec 6.4).
function writeMessage(out, plain) {
  return out && out.replicas ? replicasMessage(out, DONE) : plain
}

function RegisterDialog({ start, onClose }) {
  const [{ data: nodes }] = useLoad(() => r1Api.tree(), [])
  const options = schemaOptions(nodes)
  return (
    <CreateDialog title="Register tool" submitLabel="Register" values={start} fields={[
      { name: 'namespace_id', label: 'Schema', type: 'select', required: true, options,
        help: 'Whoever may read this schema in a workspace bound to its catalog may use the tool there.' },
      { name: 'kind', label: 'Kind', type: 'select', required: true, default: 'tool',
        options: Object.entries(KIND).map(([value, label]) => ({ value, label })) },
      { name: 'name', label: 'Name', type: 'text', required: true,
        help: 'A tool as the model names it (1-128 of A-Z a-z 0-9 _ . : -); an MCP server as in mcp__<server>__<tool> (1-64 of A-Z a-z 0-9 _ -).',
        validate: (v, vals) => (toolKeyValid(String(v).trim(), vals.kind) ? null
          : (vals.kind === 'mcp_server' ? 'An MCP server name is 1-64 of A-Z a-z 0-9 _ -' : 'A tool name is 1-128 of A-Z a-z 0-9 _ . : -')) },
      { name: 'description', label: 'Description', type: 'textarea' }]}
      onSubmit={v => accountApi.registerTool({ namespace_id: v.namespace_id, kind: v.kind, name: v.name.trim(),
        description: v.description || '' })}
      onClose={onClose} />
  )
}

function Registry() {
  const { filter, set: setScope } = useScopeFilter()
  const { data, options, loading, error, settling, reload } = useScopedList(query => accountApi.tools(query), filter)
  const [registering, setRegistering] = useState(false)
  const [removing, setRemoving] = useState(null)
  const [msg, setMsg] = useState('')
  const rows = ((data && data.tools) || []).map(t => ({
    ...t, location: [t.catalog, t.namespace].filter(Boolean).join(' › '),
    reach: rowSortText(t.scope, 'workspace'), departmentText: rowSortText(t.scope, 'department'), ownerText: t.created_by || '',
  }))
  const columns = [
    { key: 'name', label: 'Name', sortable: true, render: t => <span className="font-mono text-gray-200">{t.name}</span> },
    { key: 'kind', label: 'Kind', sortable: true, render: t => KIND[t.kind] || t.kind },
    { key: 'location', label: 'Catalog › schema', sortable: true },
    { key: 'reach', label: 'Workspace', sortable: true, render: t => <RowChips scope={t.scope} dimension="workspace" /> },
    { key: 'departmentText', label: 'Department', sortable: true, render: t => <RowChips scope={t.scope} dimension="department" /> },
    { key: 'ownerText', label: 'Owner', sortable: true, render: t => (t.created_by ? <span className="font-mono text-gray-300" title="Registered by">{t.created_by}</span> : <span className="text-gray-500">None</span>) },
    { key: 'governs', label: 'Governs', render: t => (t.governs ? <StatusBadge status="active" label="governs" />
      : <StatusBadge status="disabled" label="skipped: name breaks the rule" />) },
    { key: 'created_at', label: 'Registered', sortable: true, render: t => day(t.created_at) },
    { key: '_a', label: '', align: 'right', render: t => (
      <button type="button" className="text-[11px] font-mono text-red-300" aria-label={`Unregister ${t.name}`}
        onClick={() => setRemoving(t)}>Unregister</button>) },
  ]
  return (
    <div className="space-y-3" data-testid="account-tools-registry">
      <Status text={msg} />
      {data && data.skipped && data.skipped.length > 0 && (
        <p className="text-xs text-amber-300" data-testid="tools-skipped">
          {data.skipped.length} registration{data.skipped.length > 1 ? 's' : ''} govern nothing: the name breaks the
          naming rule of its kind. Unregister and register it again under a valid name.
        </p>
      )}
      <RowScopeFilters options={options} loading={loading} error={error && data ? error : ''} filter={filter} onChange={setScope} noun="tools" />
      <DataTable columns={columns} rows={data ? rows : data} rowKey="asset_id" loading={loading || settling} error={error}
        search={{ placeholder: 'Search tools…', fields: ['name', 'location', 'reach', 'departmentText', 'ownerText'] }}
        filters={[{ key: 'kind', label: 'Kind', options: Object.entries(KIND).map(([value, label]) => ({ value, label })) }]}
        defaultSort={{ key: 'name', dir: 'asc' }}
        empty={filterActive(filter) ? { title: 'No tools match this filter', body: 'Clear a filter to see every tool.' }
          : { title: 'No tools registered', body: 'A registered tool reaches the model only for principals who may read its schema.' }}
        actions={<button type="button" className={BTN} onClick={() => setRegistering(true)}>+ Register tool</button>} />
      {registering && (
        <RegisterDialog onClose={out => { setRegistering(false); if (out) { setMsg(writeMessage(out, 'Registered')); reload() } }} />
      )}
      {removing && (
        <ConfirmDialog title="Unregister tool" danger confirmLabel="Unregister"
          body={<>Unregister <b className="font-mono">{removing.name}</b> ({removing.location})? It becomes an
            unregistered tool: it follows the org policy for unregistered tools.</>}
          onConfirm={() => accountApi.unregisterTool(removing.asset_id)}
          onClose={out => { setRemoving(null); if (out) { setMsg(writeMessage(out, 'Unregistered')); reload() } }} />
      )}
    </div>
  )
}

function Access() {
  const [{ data, loading, error }, reload] = useLoad(() => Promise.all([accountApi.toolAccess(),
    accountApi.workspaces().catch(() => [])]), [])
  const [prefill, setPrefill] = useState(null)
  const [msg, setMsg] = useState('')
  const [access, wss] = data || [null, []]
  const wsName = new Map(wss.map(w => [w.id, w.name]))
  const counts = ((access && access.counts) || []).map(c => ({ ...c, key: `${c.workspace}:${c.tool}:${c.outcome}`,
    workspace_name: wsName.get(c.workspace) || c.workspace }))
  const unregistered = (access && access.unregistered) || []
  const outcomes = ['allowed', 'withheld', 'unregistered', 'refused']
  return (
    <div className="space-y-6" data-testid="account-tools-access">
      <Status text={msg} />
      <section className="space-y-2">
        <h2 className="text-sm font-semibold text-gray-300">Last 7 days by workspace and tool</h2>
        <DataTable rows={counts} rowKey="key" loading={loading} error={error} columns={[
          { key: 'workspace_name', label: 'Workspace', sortable: true },
          { key: 'tool', label: 'Tool', sortable: true, render: c => <span className="font-mono text-gray-200">{c.tool}</span> },
          { key: 'outcome', label: 'Outcome', sortable: true, render: c => countOutcome(c) },
          { key: 'count', label: 'Count', sortable: true, align: 'right' },
          { key: 'last_seen', label: 'Last seen', sortable: true, render: c => when(c.last_seen) }]}
          search={{ placeholder: 'Search tools…', fields: ['tool', 'workspace_name'] }}
          filters={[
            { key: 'outcome', label: 'Outcome', options: outcomes.map(o => ({ value: o, label: o })) },
            { key: 'workspace', label: 'Workspace', options: wss.map(w => ({ value: w.id, label: w.name })) }]}
          defaultSort={{ key: 'count', dir: 'desc' }} empty={{ title: 'No tool requests in the last 7 days' }} />
      </section>
      <section className="space-y-2" data-testid="account-tools-unregistered">
        <h2 className="text-sm font-semibold text-gray-300">Most-seen unregistered tools</h2>
        <DataTable rows={unregistered} rowKey="tool" loading={loading} columns={[
          { key: 'tool', label: 'Tool', sortable: true, render: u => <span className="font-mono text-gray-200">{u.tool}</span> },
          { key: 'count', label: 'Count', sortable: true, align: 'right' },
          { key: 'workspaces', label: 'Workspaces', sortable: true, align: 'right' },
          { key: 'last_seen', label: 'Last seen', sortable: true, render: u => when(u.last_seen) },
          { key: '_a', label: '', align: 'right', render: u => (
            <button type="button" className={LINK_BTN} aria-label={`Register ${u.tool}`}
              onClick={() => setPrefill(registrationFor(u.tool))}>Register</button>) }]}
          defaultSort={{ key: 'count', dir: 'desc' }} empty={{ title: 'No unregistered tools seen in the last 7 days' }} />
      </section>
      {prefill && (
        <RegisterDialog start={prefill}
          onClose={out => { setPrefill(null); if (out) { setMsg(writeMessage(out, 'Registered')); reload() } }} />
      )}
    </div>
  )
}

function Policy() {
  const [{ data, loading, error }, reload] = useLoad(() => accountApi.toolPolicy(), [])
  const [changing, setChanging] = useState(null)
  const [msg, setMsg] = useState('')
  if (error) return <Alert>{error}</Alert>
  if (loading && !data) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  const current = data && data.unregistered_tools
  const opt = (value, label) => (
    <label className="flex items-center gap-2 text-xs text-gray-300 cursor-pointer">
      <input type="radio" name="unregistered_tools" value={value} checked={current === value}
        onChange={() => { if (current !== value) setChanging(value) }} />
      <span>{label}</span>
    </label>
  )
  return (
    <div className="space-y-3" data-testid="account-tools-policy">
      <Status text={msg} />
      <h2 className="text-sm font-semibold text-gray-300">Unregistered tools</h2>
      <div className="flex gap-6" role="radiogroup" aria-label="Unregistered tools">
        {opt('allow', 'Allow')}
        {opt('withhold', 'Withhold')}
      </div>
      <p className="text-xs text-gray-400" data-testid="tool-policy-line">{policyLine(data)}</p>
      {data && data.updated_by && (
        <p className="text-[11px] text-gray-600">Changed {when(data.updated_at)} by {data.updated_by}</p>
      )}
      {changing && (
        <ConfirmDialog title="Change the tool policy" danger={changing === 'withhold'}
          confirmLabel={changing === 'withhold' ? 'Withhold' : 'Allow'}
          body={policyLine(changing)}
          onConfirm={() => accountApi.putToolPolicy(changing)}
          onClose={out => {
            setChanging(null)
            if (out) { setMsg(writeMessage(out, out.changed === false ? 'Unchanged' : 'Policy changed')); reload() }
          }} />
      )}
    </div>
  )
}

const TONE_TEXT = ok => (ok ? 'text-emerald-300' : 'text-amber-300')

function serverFields(assets, servers, editing) {
  return [
    ...(editing ? [] : [{ name: 'asset_id', label: 'MCP server asset', type: 'select', required: true,
      options: assetOptions(assets, servers),
      help: 'Register the server as an MCP server asset under Tool directory first; each asset has one gateway endpoint.' }]),
    { name: 'endpoint', label: 'Endpoint', type: 'text', required: true, placeholder: 'https://mcp.example.com/mcp',
      help: 'An https URL on a public host. Changing it withdraws the approval until the new server is reviewed.',
      validate: v => endpointError(v) },
    { name: 'credential_mode', label: 'Credential', type: 'select', required: true, options: CREDENTIAL_MODES, default: 'static',
      help: '"Shared credential": the gateway holds one secret and uses it for every caller. "Act as the caller": the gateway swaps the signed-in user\'s own token for one the server accepts, so the server sees the user, not a shared account. The shared credential is never used as a fallback.' },
    { name: 'credential_ref', label: 'Credential reference', type: 'text', placeholder: 'env:CC_MCP_SECRET_GITHUB',
      help: REF_HINT, validate: v => refError(v), visible: v => !isExchange(v) },
    { name: 'credential_header', label: 'Credential header', type: 'text', placeholder: 'Authorization (Bearer)',
      help: 'Optional. A header name to carry the secret as it is; empty sends Authorization: Bearer.',
      validate: v => headerError(v), visible: v => !isExchange(v) },
    { name: 'exchange_style', label: 'Exchange style', type: 'select', required: true, options: EXCHANGE_STYLES, default: 'entra_obo',
      visible: isExchange,
      help: 'How the identity provider swaps tokens. The standard style sends an audience that some providers ignore; the call then fails closed.' },
    { name: 'token_endpoint', label: 'Token endpoint', type: 'text', required: true, visible: isExchange,
      placeholder: 'https://login.microsoftonline.com/<tenant>/oauth2/v2.0/token',
      help: "The identity provider's token URL (https only).", validate: v => endpointError(v) },
    { name: 'exchange_audience', label: 'Audience / scope', type: 'text', required: true, visible: isExchange,
      placeholder: '<upstream-client-id>/.default',
      help: 'What the swapped token is for: the upstream API. For Microsoft Entra, <upstream app client id>/.default.' },
    { name: 'exchange_client_id', label: 'Gateway client id', type: 'text', required: true, visible: isExchange,
      help: "The gateway's own app registration (client id). The caller's user token must be issued for this app." },
    { name: 'exchange_secret_ref', label: 'Client secret reference', type: 'text', required: true, visible: isExchange,
      placeholder: 'env:CC_MCP_SECRET_OBO', help: REF_HINT,
      validate: v => refError(v) },
    { name: 'allow_opaque_token', label: 'Opaque tokens', type: 'checkbox', checkboxLabel: 'Allow opaque tokens', visible: isExchange,
      help: 'Warning: the audience of an opaque (non-JWT) token cannot be verified here. Leave off unless the provider issues no JWTs.' },
    { name: 'probe_ttl_s', label: 'Probe every (s)', type: 'text', default: '60', validate: v => ttlError(v),
      help: 'How long an observation of the server is reused before it is probed again.' },
  ]
}

function ServerDialog({ assets, servers, server, onClose }) {
  const start = server ? { endpoint: server.endpoint || '', credential_ref: server.credential_ref || '',
    credential_header: server.credential_header || '', probe_ttl_s: String(server.probe_ttl_s ?? 60),
    credential_mode: server.credential_mode || 'static', exchange_style: server.exchange_style || 'entra_obo',
    token_endpoint: server.token_endpoint || '', exchange_audience: server.exchange_audience || '',
    exchange_client_id: server.exchange_client_id || '', exchange_secret_ref: server.exchange_secret_ref || '',
    allow_opaque_token: server.allow_opaque_token === true } : undefined
  return (
    <CreateDialog title={server ? `Edit ${server.name}` : 'Register MCP server'} submitLabel={server ? 'Save' : 'Register'}
      values={start} fields={serverFields(assets, servers, !!server)}
      note={server ? 'Changing the endpoint or credential withdraws the approval.' : 'The server is probed once on save.'}
      onSubmit={async v => {
        if (!server) return accountApi.createMcpServer(serverBody(v))
        const body = serverBody(v, server)
        return Object.keys(body).length ? accountApi.updateMcpServer(server.server_id, body) : { ok: true, unchanged: true }
      }}
      onClose={onClose} />
  )
}

// Review: the observed definitions against the approved ones; Approve names the digest that was reviewed.
function ReviewDialog({ server, onClose }) {
  const [{ data, loading, error }, reload] = useLoad(() => accountApi.mcpSnapshot(server.server_id), [server.server_id])
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState('')
  const model = reviewModel(data)
  const approve = async () => {
    setBusy(true)
    setProblem('')
    try {
      onClose(await accountApi.approveMcpServer(server.server_id, model.digest))
    } catch (e) {
      if (!isScopeChange(e)) {
        setProblem(e.status === 409 ? 'The server changed while you were reviewing. The new definitions are shown: review them again.' : e.message || 'failed')
        if (e.status === 409) reload()
      }
      setBusy(false)
    }
  }
  const mark = { added: 'added', changed: 'changed', same: '' }
  return (
    <Modal title={`Review ${server.name}`} onClose={() => onClose()} testid="mcp-review" wide>
      <div className="px-5 py-4 space-y-3 text-sm text-gray-300">
        {error && <Alert>{error}</Alert>}
        {loading && !data && <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>}
        {data && (
          <>
            <p className="text-xs text-gray-400" data-testid="mcp-review-summary">{reviewSummary(model)}</p>
            {model.digest && <p className="text-[11px] text-gray-600 font-mono break-all">Digest {model.digest}</p>}
            {model.instructions && (
              <details open={model.instructions_changed}>
                <summary className="text-xs text-gray-400 cursor-pointer">
                  Server instructions{model.instructions_changed ? ' (changed)' : ''}
                </summary>
                <pre className="mt-1 whitespace-pre-wrap text-[11px] text-gray-300 bg-black/30 rounded p-2">{model.instructions}</pre>
              </details>
            )}
            <ul className="space-y-2" data-testid="mcp-review-tools">
              {model.tools.map(t => (
                <li key={t.name} className="rounded border border-white/10 p-2">
                  <div className="flex items-center gap-2">
                    <span className="font-mono text-gray-200 text-xs">{t.name}</span>
                    {mark[t.change] && <StatusBadge status={t.change === 'added' ? 'pending' : 'warning'} label={mark[t.change]} />}
                  </div>
                  {t.change === 'changed' && t.approved_description !== null && t.approved_description !== t.description && (
                    <div className="mt-1 text-[11px]">
                      <div className="text-gray-500">Approved</div>
                      <pre className="whitespace-pre-wrap text-gray-400 line-through">{t.approved_description}</pre>
                      <div className="text-gray-500 mt-1">Now</div>
                    </div>
                  )}
                  <pre className="mt-1 whitespace-pre-wrap text-[11px] text-gray-300">{t.description || '(no description)'}</pre>
                </li>
              ))}
              {model.removed.map(t => (
                <li key={`removed:${t.name}`} className="rounded border border-red-500/20 p-2">
                  <div className="flex items-center gap-2">
                    <span className="font-mono text-gray-400 text-xs line-through">{t.name}</span>
                    <StatusBadge status="withheld" label="removed" />
                  </div>
                </li>
              ))}
            </ul>
            {model.prompts.added.length + model.prompts.removed.length + model.prompts.changed.length > 0 && (
              <p className="text-[11px] text-gray-400">
                Prompts: {['added', 'changed', 'removed'].filter(k => model.prompts[k].length)
                  .map(k => `${k} ${model.prompts[k].join(', ')}`).join('; ')}
              </p>
            )}
          </>
        )}
        {problem && <Alert>{problem}</Alert>}
      </div>
      <div className="flex justify-end gap-2 px-5 py-3 border-t border-white/5">
        <button type="button" onClick={() => onClose()} className="px-3 py-1.5 rounded bg-white/5 text-gray-300 text-xs">Close</button>
        <button type="button" onClick={approve} disabled={busy || !model.canApprove}
          className="px-3 py-1.5 rounded bg-cyan-500/20 border border-cyan-500/30 text-cyan-200 text-xs font-semibold hover:bg-cyan-500/30 disabled:opacity-50">
          {busy ? 'Working…' : model.approved ? 'Approved' : 'Approve these definitions'}
        </button>
      </div>
    </Modal>
  )
}

function McpGateway() {
  const [{ data, loading, error }, reload] = useLoad(() => Promise.all([accountApi.mcpServers(), accountApi.tools()]), [])
  const [dialog, setDialog] = useState(null)  // {kind: 'new' | 'edit' | 'review' | 'remove', server?}
  const [msg, setMsg] = useState({ text: '', ok: true })
  const [servers, tools] = data ? [(data[0] && data[0].servers) || [], (data[1] && data[1].tools) || []] : [[], []]
  const rows = serverRows(servers, tools)
  const say = (text, ok = true) => setMsg({ text, ok })
  const probe = async s => {
    say(`Probing ${s.name}…`)
    try {
      const out = await accountApi.probeMcpServer(s.server_id)
      say(probeText(out.probe), probeOk(out.probe))
      reload()
    } catch (e) {
      if (!isScopeChange(e)) say(e.message || 'failed', false)
    }
  }
  const columns = [
    { key: 'name', label: 'Server', sortable: true, render: s => <span className="font-mono text-gray-200">{s.name}</span> },
    { key: 'location', label: 'Catalog › schema', sortable: true },
    { key: 'status_label', label: 'Status', render: s => <StatusBadge status={s.badge} label={s.status_label} /> },
    { key: 'endpoint', label: 'Endpoint', render: s => <span className="font-mono text-[11px] text-gray-400 break-all">{s.endpoint}</span> },
    { key: 'credential_ref', label: 'Credential', render: s => (s.credential_mode === 'exchange'
      ? <span className="text-gray-300" title="Probed with the gateway's own client token">Acts as the caller</span>
      : s.credential_ref
      ? <span className="font-mono text-[11px] text-gray-400">{s.credential_ref}</span> : <span className="text-gray-600">none</span>) },
    { key: 'observed_at', label: 'Observed', sortable: true, render: s => (s.observed_digest ? when(s.observed_at)
      : <span className="text-gray-600">not yet</span>) },
    { key: '_a', label: '', align: 'right', render: s => (
      <span className="flex gap-3 justify-end">
        <button type="button" className={LINK_BTN} aria-label={`Review ${s.name}`} disabled={!s.observed_digest}
          onClick={() => setDialog({ kind: 'review', server: s })}>Review</button>
        <button type="button" className={LINK_BTN} aria-label={`Probe ${s.name} again`} onClick={() => probe(s)}>Probe</button>
        <button type="button" className={LINK_BTN} aria-label={`Edit ${s.name}`} onClick={() => setDialog({ kind: 'edit', server: s })}>Edit</button>
        <button type="button" className="text-[11px] font-mono text-red-300" aria-label={`Remove ${s.name}`}
          onClick={() => setDialog({ kind: 'remove', server: s })}>Remove</button>
      </span>) },
  ]
  const closed = (out, done) => {
    setDialog(null)
    if (!out) return
    reload()
    say(done(out), out.probe === undefined || probeOk(out.probe))
  }
  return (
    <div className="space-y-3" data-testid="account-tools-mcp">
      {msg.text && <p className={`text-xs ${TONE_TEXT(msg.ok)}`} role="status" data-testid="action-status">{msg.text}</p>}
      <p className="text-xs text-gray-500 flex items-center gap-2">
        MCP servers the gateway fronts.
        <InfoTip label="About MCP servers">Servers the gateway fronts. AQ holds the credential (a reference to a variable or file on the host, never the
        secret itself); a team uses the server only after its definitions are approved here, and any change in them
        quarantines it until they are approved again.
        A server set to "Act as the caller" is called with the user's own token (sent by the calling app in X-CC-Subject-Token) and is probed with
        the gateway's own client token. Refusals: {Object.entries(REFUSAL_WORDS).map(([c, w]) => <span key={c} className="block"><b className="font-mono">{c}</b>: {w}</span>)}</InfoTip>
      </p>
      <DataTable columns={columns} rows={rows} rowKey="key" loading={loading} error={error}
        search={{ placeholder: 'Search servers…', fields: ['name', 'location', 'endpoint'] }}
        filters={[{ key: 'status', label: 'Status', options: [{ value: 'pending', label: 'pending' }, { value: 'approved', label: 'approved' },
          { value: 'quarantined', label: 'quarantined' }] }]}
        empty={{ title: 'No MCP servers registered', body: 'Register an MCP server asset, then give it an endpoint.' }}
        actions={<button type="button" className={BTN} onClick={() => setDialog({ kind: 'new' })}>+ Register server</button>} />
      {dialog && (dialog.kind === 'new' || dialog.kind === 'edit') && (
        <ServerDialog assets={tools} servers={servers} server={dialog.server}
          onClose={out => closed(out, o => {
            if (o.unchanged) return 'Nothing to change'
            const probed = o.probe !== undefined ? ` ${probeText(o.probe)}` : ''
            return `${dialog.kind === 'new' ? 'Registered.' : (o.reset ? 'Saved; approval withdrawn.' : 'Saved.')}${probed}`
          })} />
      )}
      {dialog && dialog.kind === 'review' && (
        <ReviewDialog server={dialog.server}
          onClose={out => closed(out, o => writeMessage(o, 'Approved'))} />
      )}
      {dialog && dialog.kind === 'remove' && (
        <ConfirmDialog title="Remove MCP server" danger confirmLabel="Remove"
          body={<>Remove <b className="font-mono">{dialog.server.name}</b> from the gateway? Its tools stop reaching the
            model. The asset stays registered.</>}
          onConfirm={() => accountApi.deleteMcpServer(dialog.server.server_id)}
          onClose={out => closed(out, o => writeMessage(o, 'Removed'))} />
      )}
    </div>
  )
}

function ToolsConsole() {
  const { tab } = useParams()
  const tabs = TABS.map(([id, label]) => ({ id, label, render: () => {
    if (id === 'access') return <Access />
    if (id === 'policy') return <Policy />
    if (id === 'mcp') return <McpGateway />
    return <Registry />
  } }))
  return <DetailPage testid="account-tools" title="Tools" tabs={tabs} tab={tab || 'registry'} tabTo={id => `/account/tools/${id}`} />
}

export default function Tools() {
  return <AccountGate><ToolsConsole /></AccountGate>
}
