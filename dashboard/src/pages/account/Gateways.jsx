import { useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import { Link } from 'react-router-dom'
import useLoad from '../../components/ds/useLoad'
import DataTable from '../../components/ds/DataTable'
import CreateDialog from '../../components/ds/CreateDialog'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import CopyField from '../../components/ds/CopyField'
import Modal from '../../components/ds/Modal'
import StatusBadge from '../../components/ds/StatusBadge'
import { BTN, day } from '../workspace/panels'
import { accountApi } from '../../workspaceApi'
import { isScopeChange } from '../../api'
import { AccountGate, PageHeader } from './common'
import {
  INBOUND_MODES, KEY_LIMIT, KEY_MAX_DAYS, KINDS, OUTBOUND_MODES, REF_HELP, RELAY_WARNING, ROTATION_STEPS, createBody, directionText,
  editPatch, emptyForm, formFromGateway, formProblem, issueBlocked, issuedNotice, keyDaysProblem, keyTone, kindLabel, liveKeys,
  modeLine, refProblem, relays, snippetItems,
} from '../../ds/gateways'
import Alert from '../../components/ds/Alert'

const INPUT = 'w-full bg-white/5 border border-white/10 rounded px-2 py-1.5 text-sm text-gray-200 placeholder:text-gray-600 focus:outline-none focus:border-cyan-500/40'
const LINK_BTN = 'text-[11px] font-mono text-cyan-300 hover:text-cyan-200'
const DANGER_BTN = 'text-[11px] font-mono text-red-300 hover:text-red-200'
const SECTION = 'glass-card p-4 space-y-3'

function Row({ id, label, help, children }) {
  return (
    <div className="grid grid-cols-[10rem_1fr] gap-3 items-start">
      <label htmlFor={id} className="text-xs text-gray-400 pt-1.5">{label}{help && isLong(help) ? <> <InfoTip label={`About ${label}`}>{help}</InfoTip></> : null}</label>
      <div>{children}{help && !isLong(help) ? <div className="mt-1 text-[11px] text-gray-500">{help}</div> : null}</div>
    </div>
  )
}

function replicasNote(out, what) {
  const r = out && out.replicas
  return r && typeof r === 'object' && Object.keys(r).length ? `${what}; every replica has acknowledged the withdrawal` : what
}

// Create or edit a gateway. An edit sends only what changed; kind is fixed once created.
function GatewayDialog({ gateway, onClose }) {
  const editing = !!gateway
  const [v, setV] = useState(() => (editing ? formFromGateway(gateway) : emptyForm()))
  const [{ data: sps }] = useLoad(() => accountApi.identityServicePrincipals().catch(() => []), [])
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const set = k => e => setV(x => ({ ...x, [k]: e.target.type === 'checkbox' ? e.target.checked : e.target.value }))
  const problem = formProblem(v)
  const patch = editing ? editPatch(gateway, v) : null
  const changed = !editing || Object.keys(patch).length > 0
  const principals = (Array.isArray(sps) ? sps : []).map(p => ({ id: p.principal_id || p.id, name: p.name || p.client_id || p.principal_id }))
    .filter(p => p.id)
  const litellm = v.kind === 'litellm'
  const submit = async e => {
    e.preventDefault()
    setBusy(true)
    setErr('')
    try {
      const out = editing ? await accountApi.updateGateway(gateway.gateway_id, patch) : await accountApi.createGateway(createBody(v))
      onClose({ ...out, edited: editing })
    } catch (x) {
      if (!isScopeChange(x)) setErr(x.message || 'failed')
      setBusy(false)
    }
  }
  return (
    <Modal title={editing ? `Edit ${gateway.name}` : 'Add a gateway'} onClose={() => onClose()} wide testid="gateway-dialog">
      <form onSubmit={submit} className="px-5 py-4 space-y-3">
        <Row id="gw-name" label="Name"><input id="gw-name" className={INPUT} value={v.name} onChange={set('name')} autoComplete="off" /></Row>
        <Row id="gw-kind" label="Kind" help={editing ? 'The kind is fixed once the gateway is registered.' : undefined}>
          <select id="gw-kind" className={INPUT} value={v.kind} onChange={set('kind')} disabled={editing}>
            {KINDS.map(k => <option key={k.value} value={k.value}>{k.label}</option>)}
          </select>
        </Row>
        <Row id="gw-base" label="Base URL" help="Where AQ reaches the gateway (outbound) and what CC_UPSTREAM is set to.">
          <input id="gw-base" className={INPUT} value={v.base_url} onChange={set('base_url')} placeholder="https://" autoComplete="off" />
        </Row>
        <Row id="gw-admin" label="Admin URL" help="Optional. Where AQ pulls the gateway's request log for reconciliation; defaults to the base URL (Portkey: api.portkey.ai).">
          <input id="gw-admin" className={INPUT} value={v.admin_url} onChange={set('admin_url')} placeholder="https://" autoComplete="off" />
        </Row>
        <Row id="gw-log" label="Log credential" help={`Optional, report-only. ${REF_HELP}`}>
          <input id="gw-log" className={INPUT} value={v.log_credential_ref} onChange={set('log_credential_ref')} placeholder="env:CC_GW_SECRET_LOG" autoComplete="off" />
        </Row>

        <fieldset className="rounded border border-white/10 p-3 space-y-3" data-testid="gw-outbound">
          <legend className="px-1 text-xs font-semibold text-gray-300">Outbound: AQ in front of the gateway</legend>
          <label className="flex items-center gap-2 text-xs text-gray-300">
            <input type="checkbox" checked={v.outbound} onChange={set('outbound')} data-testid="gw-outbound-on" />
            <span>AQ sends its upstream calls through this gateway (one outbound gateway per install)</span>
          </label>
          {v.outbound && (
            <>
              <Row id="gw-cred" label="Credentials">
                <select id="gw-cred" className={INPUT} value={v.outbound_credentials} onChange={set('outbound_credentials')}>
                  {OUTBOUND_MODES.map(m => <option key={m.value} value={m.value}>{m.label}</option>)}
                </select>
                <div className="mt-1 text-[11px] text-gray-400" data-testid="gw-cred-line">{modeLine(OUTBOUND_MODES, v.outbound_credentials)}</div>
              </Row>
              {v.outbound_credentials === 'managed' && (
                <>
                  <Row id="gw-defkey" label="Default key" help={`Used for a workspace without its own key. ${REF_HELP}`}>
                    <input id="gw-defkey" className={INPUT} value={v.default_key_ref} onChange={set('default_key_ref')} placeholder="env:CC_GW_SECRET_KEY" autoComplete="off" />
                  </Row>
                  {!litellm && (
                    <Row id="gw-defvk" label="Default virtual key" help="A Portkey virtual key reference, same form.">
                      <input id="gw-defvk" className={INPUT} value={v.default_virtual_key_ref} onChange={set('default_virtual_key_ref')} autoComplete="off" />
                    </Row>
                  )}
                </>
              )}
              {!litellm && (
                <Row id="gw-pkcfg" label="Portkey config id" help="Optional: a saved Portkey config sent with each request.">
                  <input id="gw-pkcfg" className={INPUT} value={v.portkey_config_id} onChange={set('portkey_config_id')} autoComplete="off" />
                </Row>
              )}
              {litellm && (
                <Row id="gw-hdr" label="Key header" help="Optional: the header LiteLLM reads the key from (default Authorization).">
                  <input id="gw-hdr" className={INPUT} value={v.litellm_key_header_name} onChange={set('litellm_key_header_name')} autoComplete="off" />
                </Row>
              )}
            </>
          )}
        </fieldset>

        <fieldset className="rounded border border-white/10 p-3 space-y-3" data-testid="gw-inbound">
          <legend className="px-1 text-xs font-semibold text-gray-300">Inbound: the gateway in front of AQ</legend>
          <label className="flex items-center gap-2 text-xs text-gray-300">
            <input type="checkbox" checked={v.inbound} onChange={set('inbound')} data-testid="gw-inbound-on" />
            <span>The gateway calls AQ&apos;s proxy as a provider</span>
          </label>
          {v.inbound && (
            <>
              <Row id="gw-pid" label="Service principal" help="The identity the gateway's keys act as. Create one in Account › Identity.">
                <select id="gw-pid" className={INPUT} value={v.principal_id} onChange={set('principal_id')}>
                  <option value="">Choose…</option>
                  {principals.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
                  {v.principal_id && !principals.some(p => p.id === v.principal_id) && <option value={v.principal_id}>{v.principal_id}</option>}
                </select>
              </Row>
              <Row id="gw-ident" label="Who a request is">
                <select id="gw-ident" className={INPUT} value={v.inbound_identity} onChange={set('inbound_identity')}>
                  {INBOUND_MODES.filter(m => m.value !== 'asserted' || litellm).map(m => <option key={m.value} value={m.value}>{m.label}</option>)}
                </select>
                <div className="mt-1 text-[11px] text-gray-400" data-testid="gw-ident-line">{modeLine(INBOUND_MODES, v.inbound_identity)}</div>
              </Row>
              {v.inbound_identity === 'asserted' && (
                <Row id="gw-assert" label="Assertion secret" help={`The shared secret the gateway signs with. ${REF_HELP}`}>
                  <input id="gw-assert" className={INPUT} value={v.assertion_secret_ref} onChange={set('assertion_secret_ref')} placeholder="env:CC_GW_SECRET_ASSERT" autoComplete="off" />
                </Row>
              )}
              <Row id="gw-cidr" label="Source addresses" help="Optional. Only these addresses may call AQ with a gateway key (CIDRs, one per line or comma separated). Empty: any.">
                <textarea id="gw-cidr" className={INPUT} rows={2} value={v.source_cidrs} onChange={set('source_cidrs')} placeholder="10.0.0.0/8" />
              </Row>
            </>
          )}
        </fieldset>

        {v.outbound && v.inbound && <p className="text-amber-300 text-xs" role="note" data-testid="gw-relay-warning">{RELAY_WARNING}</p>}
        {editing && <p className="text-[11px] text-gray-500">When changes apply <InfoTip label="When changes take effect">Turning a direction off, narrowing the addresses or changing credentials takes effect on every proxy within seconds.</InfoTip></p>}
        {problem && (v.name || v.base_url) && <p className="text-amber-300 text-xs" data-testid="gw-problem">{problem}</p>}
        {err && <Alert>{err}</Alert>}
        <div className="flex justify-end gap-2 pt-1">
          <button type="button" className="px-3 py-1.5 rounded bg-white/5 text-gray-300 text-xs" onClick={() => onClose()}>Cancel</button>
          <button type="submit" className={BTN} disabled={!!problem || !changed || busy} data-testid="gw-save">
            {busy ? 'Saving…' : editing ? 'Save' : 'Register'}
          </button>
        </div>
      </form>
    </Modal>
  )
}

// The key is on screen only here: copy it now, it is never shown again.
function IssuedKey({ issued, onClose }) {
  return (
    <Modal title="Copy the gateway key now" onClose={onClose} testid="gateway-key-issued">
      <div className="px-5 py-4 space-y-3">
        <Alert tone="warn">This key is shown once. AgentQila keeps only a hash, so it cannot be shown again; if you lose it, issue a new one.</Alert>
        <CopyField value={issued.token} secret label="Gateway key" testid="gateway-key-value" />
        <p className="text-[11px] text-gray-500 font-mono">prefix {issued.prefix}{issued.expiresAt ? ` · expires ${day(issued.expiresAt)}` : ''}</p>
        <p className="text-[11px] text-gray-400">Put it in the gateway&apos;s environment as <span className="font-mono">CC_GATEWAY_KEY</span>.</p>
      </div>
      <div className="flex justify-end px-5 py-3 border-t border-white/5">
        <button type="button" className={BTN} onClick={onClose} data-testid="gateway-key-done">I have copied it</button>
      </div>
    </Modal>
  )
}

function KeysPanel({ gateway, onChanged, setMsg }) {
  const [workspaces, setWorkspaces] = useState(null)
  const [issuing, setIssuing] = useState(false)
  const [issued, setIssued] = useState(null)
  const [revoking, setRevoking] = useState(null)
  const [err, setErr] = useState('')
  const blocked = issueBlocked(gateway)
  const openIssue = () => {
    setErr('')
    accountApi.workspaces().then(w => { setWorkspaces(w.filter(x => x.status !== 'archived')); setIssuing(true) },
      e => { if (!isScopeChange(e)) setErr(e.message || 'failed') })
  }
  const fields = [
    { name: 'workspace_id', label: 'Workspace', type: 'select', required: true,
      options: workspaces ? workspaces.map(w => ({ value: w.id, label: w.name })) : [],
      help: 'The key acts in this workspace; the gateway\'s service principal must be a member.' },
    { name: 'name', label: 'Name', type: 'text', required: true, placeholder: 'litellm-prod' },
    { name: 'expires_days', label: 'Expires in (days)', type: 'number', default: 30, min: 1, max: KEY_MAX_DAYS,
      validate: v => keyDaysProblem(v) || null },
  ]
  return (
    <div className="space-y-2" data-testid="gateway-keys">
      <div className="flex items-center justify-between">
        <h3 className="text-xs font-semibold text-gray-300">Gateway keys ({liveKeys(gateway).length} of {KEY_LIMIT} live)</h3>
        <button type="button" className={BTN} onClick={openIssue} disabled={!!blocked} title={blocked || undefined} data-testid="key-issue">+ Issue key</button>
      </div>
      {blocked && <p className="text-[11px] text-gray-500">{blocked}</p>}
      {err && <Alert>{err}</Alert>}
      {gateway.keys.length === 0
        ? <p className="text-xs text-gray-500">No keys yet. The gateway calls AQ with one of these.</p>
        : (
          <ul className="space-y-1">
            {gateway.keys.map(k => (
              <li key={k.token_id} className="flex flex-wrap items-center gap-3 text-xs" data-testid="key-row">
                <span className="font-mono text-gray-300">{k.prefix}</span>
                <span className="text-gray-200">{k.name}</span>
                <span className="text-gray-500 font-mono">{k.workspace_id}</span>
                <StatusBadge status={keyTone(k)} />
                <span className="text-gray-600">expires {day(k.expires_at)}{k.last_used_at ? ` · used ${day(k.last_used_at)}` : ' · never used'}</span>
                {k.status === 'active' && (
                  <button type="button" className={DANGER_BTN} aria-label={`Revoke key ${k.prefix}`} onClick={() => setRevoking(k)}>Revoke</button>)}
              </li>
            ))}
          </ul>)}
      <details className="text-[11px] text-gray-500">
        <summary className="cursor-pointer text-gray-400">Rotating a key</summary>
        <ol className="list-decimal ml-5 mt-1 space-y-0.5" data-testid="rotation-steps">{ROTATION_STEPS.map(s => <li key={s}>{s}</li>)}</ol>
      </details>
      {issuing && (
        <CreateDialog title={`Issue a key for ${gateway.name}`} submitLabel="Issue" fields={fields}
          note="The key is shown once, right after this."
          onSubmit={v => accountApi.issueGatewayKey(gateway.gateway_id, {
            workspace_id: v.workspace_id, name: String(v.name).trim(),
            ...(String(v.expires_days ?? '').trim() ? { expires_days: Number(v.expires_days) } : {}) })}
          onClose={out => { setIssuing(false); const n = issuedNotice(out); if (n) { setIssued(n); onChanged() } }} />
      )}
      {issued && <IssuedKey issued={issued} onClose={() => setIssued(null)} />}
      {revoking && (
        <ConfirmDialog title="Revoke the key" danger confirmLabel="Revoke"
          body={<>Revoke <span className="font-mono">{revoking.prefix}</span> ({revoking.name})? The gateway can no longer call AQ with it; this takes effect on every proxy within seconds.</>}
          onConfirm={() => accountApi.revokeGatewayKey(gateway.gateway_id, revoking.token_id)}
          onClose={out => { setRevoking(null); if (out) { setMsg(replicasNote(out, 'Key revoked')); onChanged() } }} />
      )}
    </div>
  )
}

function WorkspaceKeysPanel({ gateway, onChanged, setMsg }) {
  const [workspaces, setWorkspaces] = useState(null)
  const [adding, setAdding] = useState(false)
  const [removing, setRemoving] = useState(null)
  const [err, setErr] = useState('')
  const portkey = gateway.kind === 'portkey'
  if (!gateway.outbound || gateway.outbound_credentials !== 'managed') return null
  const open = () => {
    setErr('')
    accountApi.workspaces().then(w => { setWorkspaces(w.filter(x => x.status !== 'archived')); setAdding(true) },
      e => { if (!isScopeChange(e)) setErr(e.message || 'failed') })
  }
  const fields = [
    { name: 'workspace_id', label: 'Workspace', type: 'select', required: true,
      options: workspaces ? workspaces.map(w => ({ value: w.id, label: w.name })) : [] },
    { name: 'key_ref', label: 'Key', type: 'text', required: true, placeholder: 'env:CC_GW_SECRET_FIN',
      help: REF_HELP, validate: v => refProblem(v) || null },
    ...(portkey ? [{ name: 'virtual_key_ref', label: 'Virtual key', type: 'text', placeholder: 'env:CC_GW_SECRET_FIN_VK',
      validate: v => refProblem(v) || null }] : []),
  ]
  const rows = gateway.workspace_keys || []
  return (
    <div className="space-y-2" data-testid="gateway-workspace-keys">
      <div className="flex items-center justify-between">
        <h3 className="text-xs font-semibold text-gray-300">Per-workspace outbound keys</h3>
        <button type="button" className={BTN} onClick={open}>+ Set a workspace key</button>
      </div>
      <p className="text-[11px] text-gray-500">Workspace keys <InfoTip label="About workspace keys">A workspace listed here sends its own key (a reference, never the secret); others use the default key.</InfoTip></p>
      {err && <Alert>{err}</Alert>}
      {rows.map(r => (
        <div key={r.workspace_id} className="flex items-center gap-3 text-xs" data-testid="ws-key-row">
          <span className="font-mono text-gray-300">{r.workspace_id}</span>
          <span className="font-mono text-gray-500">{r.key_ref}</span>
          <button type="button" className={DANGER_BTN} aria-label={`Remove the key of ${r.workspace_id}`} onClick={() => setRemoving(r)}>Remove</button>
        </div>
      ))}
      {adding && (
        <CreateDialog title="Workspace key" submitLabel="Save" fields={fields}
          onSubmit={v => accountApi.putGatewayWorkspaceKey(gateway.gateway_id, v.workspace_id, {
            key_ref: String(v.key_ref).trim(), ...(portkey && String(v.virtual_key_ref || '').trim() ? { virtual_key_ref: String(v.virtual_key_ref).trim() } : {}) })}
          onClose={out => { setAdding(false); if (out) { setMsg('Workspace key saved'); onChanged() } }} />
      )}
      {removing && (
        <ConfirmDialog title="Remove the workspace key" danger confirmLabel="Remove"
          body={<>Remove the key of <span className="font-mono">{removing.workspace_id}</span>? Its requests use the default key.</>}
          onConfirm={() => accountApi.deleteGatewayWorkspaceKey(gateway.gateway_id, removing.workspace_id)}
          onClose={out => { setRemoving(null); if (out) { setMsg(replicasNote(out, 'Workspace key removed')); onChanged() } }} />
      )}
    </div>
  )
}

function SnippetsPanel({ gateway }) {
  const [{ data, loading, error }] = useLoad(() => accountApi.gatewaySnippet(gateway.gateway_id),
    [gateway.gateway_id, gateway.outbound, gateway.inbound, gateway.inbound_identity, gateway.updated_at])
  const items = snippetItems(data)
  return (
    <div className="space-y-2" data-testid="gateway-snippets">
      <h3 className="text-xs font-semibold text-gray-300">Configuration snippets</h3>
      {error && <Alert>{error}</Alert>}
      {loading && !data && <p className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</p>}
      {data && items.length === 0 && <p className="text-xs text-gray-500">Turn on a direction to get a snippet.</p>}
      {items.map(s => (
        <div key={s.key} className="space-y-1">
          <CopyField multiline value={s.text} label={s.title} testid="snippet" />
          {s.placeholders.length > 0 && (
            <p className="text-[11px] text-amber-300">Replace before use: <span className="font-mono">{s.placeholders.join(', ')}</span>. Snippets never contain a key.</p>
          )}
        </div>
      ))}
    </div>
  )
}

function Detail({ gateway, onChanged, setMsg, onEdit, onDelete }) {
  return (
    <div className={SECTION} data-testid="gateway-detail">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-sm font-bold text-white">{gateway.name} <span className="text-gray-500 font-normal font-mono text-xs">{gateway.gateway_id}</span></h2>
          <p className="text-[11px] text-gray-500">{kindLabel(gateway.kind)} · {directionText(gateway)}
            {gateway.outbound ? ` · outbound ${gateway.outbound_credentials}` : ''}{gateway.inbound ? ` · inbound ${gateway.inbound_identity}` : ''}</p>
        </div>
        <div className="flex gap-3">
          <Link className={LINK_BTN} to="/account/cost/reconciliation">Reconciliation</Link>
          <button type="button" className={LINK_BTN} onClick={onEdit}>Edit</button>
          <button type="button" className={DANGER_BTN} onClick={onDelete}>Delete</button>
        </div>
      </div>
      {relays(gateway) && <p className="text-amber-300 text-xs" role="note" data-testid="detail-relay-warning">{RELAY_WARNING}</p>}
      {gateway.inbound && (
        <p className="text-[11px] text-gray-400">
          Inbound: {modeLine(INBOUND_MODES, gateway.inbound_identity)}
          {(gateway.source_cidrs || []).length ? ` Only ${gateway.source_cidrs.join(', ')} may call.` : ' Any address may call with a valid key.'}
        </p>
      )}
      {gateway.outbound && <p className="text-[11px] text-gray-400">Outbound: {modeLine(OUTBOUND_MODES, gateway.outbound_credentials)}</p>}
      {gateway.inbound && <KeysPanel gateway={gateway} onChanged={onChanged} setMsg={setMsg} />}
      <WorkspaceKeysPanel gateway={gateway} onChanged={onChanged} setMsg={setMsg} />
      <SnippetsPanel gateway={gateway} />
    </div>
  )
}

function GatewaysConsole() {
  const [{ data, loading, error }, reload] = useLoad(() => accountApi.gateways(), [])
  const [dialog, setDialog] = useState(null)  // {gateway?}
  const [deleting, setDeleting] = useState(null)
  const [openId, setOpenId] = useState(null)
  const [msg, setMsg] = useState('')
  const rows = (data || []).map(g => ({ ...g, dirs: directionText(g), liveKeys: liveKeys(g).length }))
  const open = rows.find(g => g.gateway_id === openId) || null
  const columns = [
    { key: 'name', label: 'Gateway', sortable: true, render: g => (
      <button type="button" className="text-cyan-300 hover:underline text-left" onClick={() => setOpenId(g.gateway_id === openId ? null : g.gateway_id)}>{g.name}</button>) },
    { key: 'kind', label: 'Kind', sortable: true, render: g => kindLabel(g.kind) },
    { key: 'dirs', label: 'Directions', sortable: true, render: g => (
      <span>{g.dirs}{relays(g) && <span className="text-amber-300" title={RELAY_WARNING}> ⚠</span>}</span>) },
    { key: 'base_url', label: 'Base URL', render: g => <span className="font-mono text-[11px] text-gray-400">{g.base_url}</span> },
    { key: 'liveKeys', label: 'Live keys', sortable: true, align: 'right', render: g => (g.inbound ? g.liveKeys : '—') },
    { key: 'org_id', label: 'Organization', sortable: true, render: g => <span className="font-mono text-[11px] text-gray-500">{g.org_id}</span> },
    { key: '_a', label: '', align: 'right', render: g => (
      <span className="flex justify-end gap-3">
        <button type="button" className={LINK_BTN} aria-label={`Edit ${g.name}`} onClick={() => setDialog({ gateway: g })}>Edit</button>
        <button type="button" className={DANGER_BTN} aria-label={`Delete ${g.name}`} onClick={() => setDeleting(g)}>Delete</button>
      </span>) },
  ]
  return (
    <div className="space-y-4" data-testid="account-gateways">
      <PageHeader title="Gateways" />
      <p className="text-xs text-gray-400 flex items-center gap-2">
        Put AgentQila in front of or behind a Portkey or LiteLLM gateway.
        <InfoTip label="About Gateways">Register a Portkey or LiteLLM gateway to put AgentQila in front of it (outbound), behind it (inbound), or both.
        Every key is a reference or is shown once; nothing here stores a secret. Spend is checked against the gateway&apos;s own
        figures in <Link className="text-cyan-300 hover:underline" to="/account/cost/reconciliation">Cost › Reconciliation</Link>.</InfoTip>
      </p>
      {msg && <p className="text-xs text-emerald-300" role="status" data-testid="action-status">{msg}</p>}
      <DataTable testid="gateways-table" columns={columns} rows={rows} rowKey="gateway_id" loading={loading} error={error}
        search={{ placeholder: 'Search gateways…', fields: ['name', 'kind', 'base_url'] }} defaultSort={{ key: 'name', dir: 'asc' }}
        empty={{ title: 'No gateways', body: 'Register a Portkey or LiteLLM gateway to route through it or to receive its traffic.' }}
        actions={<button type="button" className={BTN} onClick={() => setDialog({ gateway: null })} data-testid="gateway-add">+ Add a gateway</button>} />
      {open && <Detail gateway={open} onChanged={reload} setMsg={setMsg}
        onEdit={() => setDialog({ gateway: open })} onDelete={() => setDeleting(open)} />}
      {dialog && (
        <GatewayDialog gateway={dialog.gateway}
          onClose={out => {
            setDialog(null)
            if (out) {
              setMsg(replicasNote(out, out.edited ? 'Gateway saved' : 'Gateway registered'))
              if (out.gateway_id) setOpenId(out.gateway_id)
              reload()
            }
          }} />
      )}
      {deleting && (
        <ConfirmDialog title="Delete the gateway" danger confirmLabel="Delete"
          body={<>Delete <b>{deleting.name}</b>? Its keys stop working and its workspace keys are removed; this takes effect on every proxy
            within seconds. Past reconciliation history goes with it.</>}
          onConfirm={() => accountApi.deleteGateway(deleting.gateway_id)}
          onClose={out => { setDeleting(null); if (out) { setMsg(replicasNote(out, 'Gateway deleted')); if (openId === deleting.gateway_id) setOpenId(null); reload() } }} />
      )}
    </div>
  )
}

export default function Gateways() {
  return <AccountGate><GatewaysConsole /></AccountGate>
}
