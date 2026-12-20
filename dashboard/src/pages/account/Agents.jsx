import { useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import { useParams } from 'react-router-dom'
import DetailPage from '../../components/ds/DetailPage'
import DataTable from '../../components/ds/DataTable'
import CreateDialog from '../../components/ds/CreateDialog'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import StatusBadge from '../../components/ds/StatusBadge'
import CopyField from '../../components/ds/CopyField'
import Modal from '../../components/ds/Modal'
import useLoad from '../../components/ds/useLoad'
import useScopedList from '../../components/ds/useScopedList'
import { RowChips, RowScopeFilters, useScopeFilter } from '../../components/ds/ScopeFilters'
import { filterActive, rowSortText } from '../../ds/scopeFilter'
import { BTN } from '../workspace/panels'
import { FORWARD_IDENTITY, NUMBERS, REF_HINT, SUBJECTS, agentBody, agentRows, assetOptions, callerWorkspaces,
  cardUrlError, headerError, intError, probeOk, probeText, refError, reviewModel, reviewSummary } from '../../ds/a2aGateway'
import { isScopeChange } from '../../api'
import { accountApi, replicasMessage } from '../../workspaceApi'
import { AccountGate } from './common'
import Alert from '../../components/ds/Alert'
import OwnerChip, { OwnerSelect } from '../../components/ds/OwnerChip'

// Account › Agents (C3 R4): the A2A gateway. Remote A2A agents registered on an `agent` asset: the card URL and the
// credential reference AQ calls them with, the card review (the observed card against the approved one, approved by
// its digest), and enabling an agent as a caller with its own client credentials (shown once). The tab is in the URL
// (/account/agents/:tab). Every decision is the server's; this page only shows its answers.

const TABS = [['a2a', 'A2A gateway']]
const DONE = 'Withdrawn on all proxies'
const LINK_BTN = 'text-[11px] font-mono text-cyan-300 hover:text-cyan-200 disabled:opacity-40'
const TONE_TEXT = ok => (ok ? 'text-emerald-300' : 'text-amber-300')
const NUMBER_LABELS = { probe_ttl_s: 'Probe every (s)', max_depth: 'Max delegation depth', caller_rpm: 'Calls per minute per caller',
  caller_open_tasks: 'Open tasks per caller' }
const NUMBER_HELP = {
  probe_ttl_s: 'How long an observed card is reused before it is fetched again (15-3600).',
  max_depth: 'How many agent links a delegation chain may hold when it reaches this agent (1-7).',
  caller_rpm: 'Per caller, across every proxy.',
  caller_open_tasks: 'Unfinished tasks one caller may hold at this agent.',
}

function when(iso) {
  return iso ? String(iso).slice(0, 16).replace('T', ' ') : '—'
}

function writeMessage(out, plain) {
  return out && out.replicas ? replicasMessage(out, DONE) : plain
}

function agentFields(assets, editing) {
  return [
    ...(editing ? [] : [{ name: 'asset_id', label: 'Agent asset', type: 'select', required: true, options: assetOptions(assets),
      help: 'Register the agent as an `agent` asset in a schema first (Catalog Explorer); its name is the gateway path.' }]),
    { name: 'card_url', label: 'Agent card URL', type: 'text', required: true,
      placeholder: 'https://agent.example.com/.well-known/agent-card.json',
      help: 'An https URL on a public host. Changing it withdraws the approval until the new card is reviewed.',
      validate: v => cardUrlError(v) },
    { name: 'credential_ref', label: 'Credential reference', type: 'text', placeholder: 'env:CC_A2A_SECRET_PLANNER',
      help: REF_HINT, validate: v => refError(v) },
    { name: 'credential_header', label: 'Credential header', type: 'text', placeholder: 'Authorization (Bearer)',
      help: 'Optional. A header name to carry the secret as it is; empty sends Authorization: Bearer.',
      validate: v => headerError(v) },
    ...NUMBERS.map(([name, lo, hi]) => ({ name, label: NUMBER_LABELS[name], type: 'text', help: NUMBER_HELP[name],
      validate: v => intError(v, lo, hi) })),
    { name: 'delegation', label: 'Delegation', type: 'checkbox', checkboxLabel: 'Issue delegation tickets (the agent calls on through AQ as the chain)' },
    { name: 'forward_identity', label: 'Forward identity', type: 'select', required: true, default: 'none',
      options: FORWARD_IDENTITY.map(v => ({ value: v, label: v === 'cc_jwt' ? 'AQ delegation assertion (signed JWT)' : 'none' })) },
    { name: 'subject', label: 'Assertion subject', type: 'select', required: true, default: 'pairwise',
      options: SUBJECTS.map(v => ({ value: v, label: v === 'pairwise' ? 'pairwise id (no usernames leave the org)' : 'principal id' })) },
    { name: 'allow_binary_parts', label: 'Binary parts', type: 'checkbox', checkboxLabel: 'Allow parts AQ cannot scan (binary files)' },
  ]
}

function startValues(a) {
  if (!a) return undefined
  const out = { card_url: a.card_url || '', credential_ref: a.credential_ref || '', credential_header: a.credential_header || '',
    delegation: a.delegation === true, allow_binary_parts: a.allow_binary_parts === true,
    forward_identity: a.forward_identity || 'none', subject: a.subject || 'pairwise' }
  for (const [k] of NUMBERS) out[k] = a[k] === undefined || a[k] === null ? '' : String(a[k])
  return out
}

function AgentDialog({ assets, agent, onClose }) {
  return (
    <CreateDialog title={agent ? `Edit ${agent.name}` : 'Register A2A agent'} submitLabel={agent ? 'Save' : 'Register'} wide
      values={startValues(agent)} fields={agentFields(assets, !!agent)}
      note={agent ? 'Changing the card URL or credential withdraws the approval.' : 'The card is fetched once on save.'}
      onSubmit={async v => {
        if (!agent) return accountApi.createA2aAgent(agentBody(v))
        const body = agentBody(v, agent)
        return Object.keys(body).length ? accountApi.updateA2aAgent(agent.agent_id, body) : { ok: true, unchanged: true }
      }}
      onClose={onClose} />
  )
}

function KeyedChanges({ label, d }) {
  const parts = ['added', 'changed', 'removed'].filter(k => d[k].length).map(k => `${k} ${d[k].join(', ')}`)
  return parts.length ? <p className="text-[11px] text-gray-400">{label}: {parts.join('; ')}</p> : null
}

// Review: the observed card against the approved one; Approve names the digest that was reviewed.
export function ReviewDialog({ agent, onClose }) {
  const [{ data, loading, error }, reload] = useLoad(() => accountApi.a2aCard(agent.agent_id), [agent.agent_id])
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState('')
  const model = reviewModel(data)
  const approve = async () => {
    setBusy(true)
    setProblem('')
    try {
      onClose(await accountApi.approveA2aAgent(agent.agent_id, model.digest))
    } catch (e) {
      if (!isScopeChange(e)) {
        setProblem(e.status === 409 ? 'The card changed while you were reviewing. The new card is shown: review it again.' : e.message || 'failed')
        if (e.status === 409) reload()
      }
      setBusy(false)
    }
  }
  return (
    <Modal title={`Review ${agent.name}`} onClose={() => onClose()} testid="a2a-review" wide>
      <div className="px-5 py-4 space-y-3 text-sm text-gray-300">
        {error && <Alert>{error}</Alert>}
        {loading && !data && <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>}
        {data && (
          <>
            <p className="text-xs text-gray-400" data-testid="a2a-review-summary">{reviewSummary(model)}</p>
            {model.digest && <p className="text-[11px] text-gray-600 font-mono break-all">Digest {model.digest}{model.signed ? ' · signed upstream (not verified)' : ''}</p>}
            <ul className="space-y-2" data-testid="a2a-review-skills">
              {model.skills.map(s => (
                <li key={s.id} className="rounded border border-white/10 p-2">
                  <div className="flex items-center gap-2">
                    <span className="font-mono text-gray-200 text-xs">{s.id}</span>
                    {s.name && <span className="text-xs text-gray-400">{s.name}</span>}
                    {s.change !== 'same' && <StatusBadge status={s.change === 'added' ? 'pending' : 'warning'} label={s.change} />}
                  </div>
                  {s.change === 'changed' && s.approved_description !== null && s.approved_description !== s.description && (
                    <div className="mt-1 text-[11px]">
                      <div className="text-gray-500">Approved</div>
                      <pre className="whitespace-pre-wrap text-gray-400 line-through">{s.approved_description}</pre>
                      <div className="text-gray-500 mt-1">Now</div>
                    </div>
                  )}
                  <pre className="mt-1 whitespace-pre-wrap text-[11px] text-gray-300">{s.description || '(no description)'}</pre>
                </li>
              ))}
              {model.removed.map(s => (
                <li key={`removed:${s.id}`} className="rounded border border-red-500/20 p-2">
                  <div className="flex items-center gap-2">
                    <span className="font-mono text-gray-400 text-xs line-through">{s.id}</span>
                    <StatusBadge status="withheld" label="removed" />
                  </div>
                </li>
              ))}
            </ul>
            <KeyedChanges label="Extended card skills" d={model.extended_skills} />
            <KeyedChanges label="Security schemes" d={model.security_schemes} />
            <KeyedChanges label="Extensions" d={model.extensions} />
            {model.card && (
              <details>
                <summary className="text-xs text-gray-400 cursor-pointer">Full card</summary>
                <pre className="mt-1 max-h-96 overflow-auto whitespace-pre-wrap break-all text-[11px] text-gray-300 bg-black/30 rounded p-2"
                  data-testid="a2a-review-card">{model.card}</pre>
              </details>
            )}
          </>
        )}
        {problem && <Alert>{problem}</Alert>}
      </div>
      <div className="flex justify-end gap-2 px-5 py-3 border-t border-white/5">
        <button type="button" onClick={() => onClose()} className="px-3 py-1.5 rounded bg-white/5 text-gray-300 text-xs">Close</button>
        <button type="button" onClick={approve} disabled={busy || !model.canApprove}
          className="px-3 py-1.5 rounded bg-cyan-500/20 border border-cyan-500/30 text-cyan-200 text-xs font-semibold hover:bg-cyan-500/30 disabled:opacity-50">
          {busy ? 'Working…' : model.approved ? 'Approved' : 'Approve this card'}
        </button>
      </div>
    </Modal>
  )
}

// AG5: enable the agent as a caller in chosen workspaces; the new client secret is shown once.
function CallerDialog({ agent, assets, onClose }) {
  const [made, setMade] = useState(null)
  const options = callerWorkspaces(assets, agent.asset_id)
  if (made) {
    return (
      <Modal title={`${agent.name} is a caller`} onClose={() => onClose(made)} testid="a2a-caller-secret">
        <div className="px-5 py-4 space-y-3">
          <p className="text-xs text-amber-200">Copy the secret now; it is not shown again.</p>
          <CopyField value={made.client_id} label="Client id" testid="a2a-client-id" />
          <CopyField value={made.client_secret} label="Client secret" secret testid="a2a-client-secret" />
          <p className="text-[11px] text-gray-500">
            The agent gets a workspace token with <span className="font-mono">POST /oauth/token</span>
            {' '}(<span className="font-mono">grant_type=client_credentials</span>, its client id and secret, and
            {' '}<span className="font-mono">workspace</span>). Give its principal grants like any other.
          </p>
        </div>
        <div className="flex justify-end px-5 py-3 border-t border-white/5">
          <button type="button" className={BTN} onClick={() => onClose(made)}>Done</button>
        </div>
      </Modal>
    )
  }
  return (
    <CreateDialog title={`Enable ${agent.name} as a caller`} submitLabel="Enable and issue credentials"
      note="A new client credential is issued each time."
      fields={[{ name: 'workspaces', label: 'Workspaces', type: 'multiselect', required: true, options,
        help: 'Where the agent may call LLMs, MCP servers and other agents as itself (workspaces that bind its catalog).' }]}
      onSubmit={v => accountApi.enableA2aCaller(agent.agent_id, v.workspaces)}
      onClose={out => (out ? setMade(out) : onClose())} />
  )
}

function A2aGateway() {
  const { filter, set: setScope } = useScopeFilter()
  const { data, options, loading, error, settling, reload } = useScopedList(query => accountApi.a2aAgents(query), filter)
  const [dialog, setDialog] = useState(null)  // {kind: new | edit | review | remove | disable | caller | uncall, agent?}
  const [msg, setMsg] = useState({ text: '', ok: true })
  const agents = (data && data.agents) || []
  const assets = (data && data.assets) || []
  const rows = agentRows(agents, assets).map(a => ({ ...a, workspaceText: rowSortText(a.scope, 'workspace'), departmentText: rowSortText(a.scope, 'department'), ownerText: a.created_by || '' }))
  const say = (text, ok = true) => setMsg({ text, ok })
  const probe = async a => {
    say(`Fetching the card of ${a.name}…`)
    try {
      const out = await accountApi.probeA2aAgent(a.agent_id)
      say(probeText(out.probe), probeOk(out.probe))
      reload()
    } catch (e) {
      if (!isScopeChange(e)) say(e.message || 'failed', false)
    }
  }
  const columns = [
    { key: 'name', label: 'Agent', sortable: true, render: a => <span className="font-mono text-gray-200">{a.name}</span> },
    { key: 'location', label: 'Catalog › schema', sortable: true },
    { key: 'workspaceText', label: 'Workspace', sortable: true, render: a => <RowChips scope={a.scope} dimension="workspace" /> },
    { key: 'departmentText', label: 'Department', sortable: true, render: a => <RowChips scope={a.scope} dimension="department" /> },
    { key: 'ownerText', label: 'Owner', sortable: true, render: a => (a.created_by ? <span className="font-mono text-gray-300" title="Registered by">{a.created_by}</span> : <span className="text-gray-500">None</span>) },
    { key: 'status_label', label: 'Status', render: a => <StatusBadge status={a.badge} label={a.status_label} /> },
    { key: 'card_url', label: 'Card URL', render: a => <span className="font-mono text-[11px] text-gray-400 break-all">{a.card_url}</span> },
    { key: 'credential_ref', label: 'Credential', render: a => (a.credential_ref
      ? <span className="font-mono text-[11px] text-gray-400">{a.credential_ref}</span> : <span className="text-gray-600">none</span>) },
    { key: 'caller_label', label: 'Caller', render: a => (
      <span className="flex flex-wrap items-center gap-2">
        <span className="text-[11px] text-gray-400">{a.caller_label}</span>
        {a.caller && a.caller.enabled ? <>
          <OwnerChip chip={a.caller.owner_chip} testid={`a2a-caller-owner-${a.agent_id}`} />
          <OwnerSelect value={a.caller.owner_principal_id || ''} label={`Accountable owner of ${a.name}`} testid={`a2a-caller-owner-select-${a.agent_id}`}
            onChange={id => { accountApi.identitySetServicePrincipalOwner(a.asset_id, id).then(reload).catch(e => { if (!isScopeChange(e)) say(e.message || 'failed', false) }) }} />
        </> : null}
      </span>) },
    { key: 'observed_at', label: 'Observed', sortable: true, render: a => (a.observed_digest ? when(a.observed_at)
      : <span className="text-gray-600">not yet</span>) },
    { key: '_a', label: '', align: 'right', render: a => (
      <span className="flex gap-3 justify-end flex-wrap">
        <button type="button" className={LINK_BTN} aria-label={`Review ${a.name}`} disabled={!a.observed_digest}
          onClick={() => setDialog({ kind: 'review', agent: a })}>Review</button>
        <button type="button" className={LINK_BTN} aria-label={`Fetch the card of ${a.name} again`} onClick={() => probe(a)}>Probe</button>
        <button type="button" className={LINK_BTN} aria-label={`Edit ${a.name}`} onClick={() => setDialog({ kind: 'edit', agent: a })}>Edit</button>
        {a.caller && a.caller.enabled
          ? <button type="button" className={LINK_BTN} aria-label={`Stop ${a.name} calling`} onClick={() => setDialog({ kind: 'uncall', agent: a })}>Stop caller</button>
          : <button type="button" className={LINK_BTN} aria-label={`Enable ${a.name} as a caller`} disabled={a.status === 'disabled'}
              onClick={() => setDialog({ kind: 'caller', agent: a })}>Enable caller</button>}
        <button type="button" className={LINK_BTN} aria-label={`${a.status === 'disabled' ? 'Enable' : 'Disable'} ${a.name}`}
          onClick={() => setDialog({ kind: 'disable', agent: a })}>{a.status === 'disabled' ? 'Enable' : 'Disable'}</button>
        <button type="button" className="text-[11px] font-mono text-red-300" aria-label={`Remove ${a.name}`}
          onClick={() => setDialog({ kind: 'remove', agent: a })}>Remove</button>
      </span>) },
  ]
  const closed = (out, done) => {
    setDialog(null)
    if (!out) return
    reload()
    say(done(out), out.probe === undefined || probeOk(out.probe))
  }
  const d = dialog
  return (
    <div className="space-y-3" data-testid="account-agents-a2a">
      {msg.text && <p className={`text-xs ${TONE_TEXT(msg.ok)}`} role="status" data-testid="action-status">{msg.text}</p>}
      <p className="text-xs text-gray-500 flex items-center gap-2">
        Remote A2A agents the gateway fronts.
        <InfoTip label="About A2A agents">Remote A2A agents the gateway fronts. AQ holds the credential (a reference to a variable or file on the host,
        never the secret itself); members call an agent only after its card is approved here, and any change in the
        card quarantines it until it is approved again.</InfoTip>
      </p>
      <RowScopeFilters options={options} loading={loading} error={error && data ? error : ''} filter={filter} onChange={setScope} noun="agents" />
      <DataTable columns={columns} rows={data ? rows : data} rowKey="key" loading={loading || settling} error={error}
        search={{ placeholder: 'Search agents…', fields: ['name', 'location', 'card_url', 'workspaceText', 'departmentText', 'ownerText'] }}
        filters={[{ key: 'status', label: 'Status', options: ['pending', 'approved', 'quarantined', 'disabled'].map(v => ({ value: v, label: v })) }]}
        empty={filterActive(filter) ? { title: 'No agents match this filter', body: 'Clear a filter to see every agent.' }
          : { title: 'No A2A agents registered', body: 'Register an `agent` asset in a schema, then give it a card URL here.' }}
        actions={<button type="button" className={BTN} onClick={() => setDialog({ kind: 'new' })}>+ Register agent</button>} />
      {d && (d.kind === 'new' || d.kind === 'edit') && (
        <AgentDialog assets={assets} agent={d.agent}
          onClose={out => closed(out, o => {
            if (o.unchanged) return 'Nothing to change'
            const probed = o.probe !== undefined ? ` ${probeText(o.probe)}` : ''
            return `${d.kind === 'new' ? 'Registered.' : (o.reset ? 'Saved; approval withdrawn.' : 'Saved.')}${probed}`
          })} />
      )}
      {d && d.kind === 'review' && <ReviewDialog agent={d.agent} onClose={out => closed(out, o => writeMessage(o, 'Approved'))} />}
      {d && d.kind === 'caller' && (
        <CallerDialog agent={d.agent} assets={assets} onClose={out => closed(out, () => `${d.agent.name} is a caller.`)} />
      )}
      {d && d.kind === 'uncall' && (
        <ConfirmDialog title="Stop the agent calling" danger confirmLabel="Stop and revoke"
          body={<>Disable <b className="font-mono">{d.agent.name}</b> as a caller? Its client credentials and tokens are
            revoked at once; its own grants stay for when it is enabled again.</>}
          onConfirm={() => accountApi.disableA2aCaller(d.agent.agent_id)}
          onClose={out => closed(out, o => writeMessage(o, `Revoked ${o.revoked} credential${o.revoked === 1 ? '' : 's'}`))} />
      )}
      {d && d.kind === 'disable' && (
        <ConfirmDialog title={d.agent.status === 'disabled' ? 'Enable agent' : 'Disable agent'} danger={d.agent.status !== 'disabled'}
          confirmLabel={d.agent.status === 'disabled' ? 'Enable' : 'Disable'}
          body={d.agent.status === 'disabled'
            ? <>Enable <b className="font-mono">{d.agent.name}</b> again? It returns to pending: its card is reviewed and approved again before anyone calls it.</>
            : <>Disable <b className="font-mono">{d.agent.name}</b>? Every call is refused at once, and so are its own calls as a caller.</>}
          onConfirm={() => accountApi.updateA2aAgent(d.agent.agent_id, { disabled: d.agent.status !== 'disabled' })}
          onClose={out => closed(out, o => writeMessage(o, 'Saved'))} />
      )}
      {d && d.kind === 'remove' && (
        <ConfirmDialog title="Remove A2A agent" danger confirmLabel="Remove"
          body={<>Remove <b className="font-mono">{d.agent.name}</b> from the gateway? Its tasks end, its caller credentials
            are revoked. The asset stays registered.</>}
          onConfirm={() => accountApi.deleteA2aAgent(d.agent.agent_id)}
          onClose={out => closed(out, o => writeMessage(o, 'Removed'))} />
      )}
    </div>
  )
}

function AgentsConsole() {
  const { tab } = useParams()
  const tabs = TABS.map(([id, label]) => ({ id, label, render: () => <A2aGateway /> }))
  return <DetailPage testid="account-agents" title="Agents" tabs={tabs} tab={tab || 'a2a'} tabTo={id => `/account/agents/${id}`} />
}

export default function Agents() {
  return <AccountGate><AgentsConsole /></AccountGate>
}
