import { useState } from 'react'
import DataTable from '../../components/ds/DataTable'
import CreateDialog from '../../components/ds/CreateDialog'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import StatusBadge from '../../components/ds/StatusBadge'
import CopyField, { maskSecret } from '../../components/ds/CopyField'
import useLoad from '../../components/ds/useLoad'
import { tokenStatus } from '../../ds/badges'
import { snippets } from '../../ds/snippets'
import {
  ROLE_HELP, confirmMatches, deleteControl, refusalText, removeControl, roleControl, stepsDown, transferTargets,
} from '../../ds/workspaceRoles'
import { embeddedSnippets } from '../../ds/runtime'
import { accountApi, replicasMessage, wsApi } from '../../workspaceApi'
import { useStore } from '../../store'
import Alert from '../../components/ds/Alert'
import LocalTokensNote from '../../components/ds/LocalTokensNote'
import ProfileMapping from '../../components/ds/ProfileMapping'

// Panels shared by the workspace Settings page and the Account console's workspace detail: members, tokens and
// bound catalogs.

export const BTN = 'px-3 py-1.5 rounded bg-cyan-500/15 border border-cyan-500/30 text-cyan-200 text-xs font-mono hover:bg-cyan-500/25'
const LINK_BTN = 'text-[11px] font-mono text-cyan-300 hover:text-cyan-200'
const DANGER_BTN = 'text-[11px] font-mono text-red-300 hover:text-red-200'

export function day(iso) {
  return iso ? String(iso).slice(0, 10) : '—'
}

function Status({ text }) {
  return text ? <p className="text-xs text-emerald-300" role="status" data-testid="action-status">{text}</p> : null
}

// ---- Members ----

const SELECT = 'cc-role-select bg-white/5 border border-white/10 rounded px-1 py-0.5 text-xs text-gray-200 disabled:opacity-60'

// The role cell of one member: a dropdown of the fixed role set. An option the person's org role does not allow is
// disabled and the reason is written under the control (the server decides; this shows it). The last workspace admin
// is a disabled control with its reason; a group row is read-only.
export function RoleCell({ m, canManage, onRole }) {
  const c = roleControl(m, canManage)
  if (c.kind === 'text') return <span className="cc-chip" data-testid={`role-${m.principal_id}`} title={c.reason || undefined}>{c.value}</span>
  const off = c.options.filter(o => o.disabled)
  return (
    <span className="cc-role-cell">
      <select aria-label={`Role of ${m.principal_id}`} data-testid={`role-${m.principal_id}`} value={c.value} disabled={c.disabled}
        title={c.reason || undefined} onChange={e => onRole && onRole(m, e.target.value)} className={SELECT}>
        {c.options.map(o => <option key={o.value} value={o.value} disabled={o.disabled} title={o.reason}>{o.label}</option>)}
      </select>
      {/* one short chip each; the sentence is in its title. The role limit itself is said once above the table, and each disabled option carries its reason */}
      {c.kind === 'locked' && <span className="cc-chip warn" data-testid="last-admin-reason" title={c.reason}>last admin</span>}
      {off.length > 0 && <span className="sr-only" data-testid="cap-reason">{off.map(o => `${o.value}: ${o.reason}`).join(' · ')}</span>}
      {c.note && <span className="cc-chip warn" data-testid="capped-note" title={c.note}>capped to {m.effective_role || m.cap || 'lower'}</span>}
    </span>
  )
}

// Danger zone of the Account console's workspace: delete an archived workspace after typing its name. Org admins only
// (the caller passes it only to them); the control says why it is off.
export function DangerZone({ workspace, onDelete, onDone }) {
  const c = deleteControl(workspace)
  const [open, setOpen] = useState(false)
  if (!c.visible) return null
  return (
    <div className="mt-6 rounded border border-red-500/30 p-3 space-y-2" data-testid="danger-zone">
      <h3 className="text-xs font-semibold text-red-300">Danger zone</h3>
      <p className="cc-text-meta text-gray-500">Deleting erases the workspace's recorded activity and removes its members, catalogs,
        tokens and budgets, then the workspace itself. It cannot be undone.</p>
      <button type="button" disabled={c.disabled} title={c.reason || undefined} data-testid="delete-workspace" onClick={() => setOpen(true)}
        className="px-3 py-1.5 rounded bg-red-500/15 border border-red-500/30 text-red-200 text-xs font-mono hover:bg-red-500/25 disabled:opacity-50">
        Delete workspace
      </button>
      {c.disabled && <p className="cc-text-meta text-gray-500" data-testid="delete-reason">{c.reason}</p>}
      {open && (
        <CreateDialog title={`Delete ${workspace.name}`} submitLabel="Delete workspace"
          note="This cannot be undone."
          fields={[{ name: 'confirm', label: 'Workspace name', type: 'text', required: true, placeholder: workspace.name,
            help: `Type ${workspace.name} to confirm`,
            validate: v => (confirmMatches(workspace, v) ? null : 'Type the workspace name exactly') }]}
          onSubmit={v => onDelete(v.confirm).catch(e => { throw new Error(refusalText(e.message)) })}
          onClose={out => { setOpen(false); if (out && onDone) onDone(out) }} />
      )}
    </div>
  )
}

export function MembersPanel({ ws, canManage, principals, workspace, canDelete, onDeleted, me }) {
  const user = useStore(s => s.user)
  const self = me || (user && (user.username || user.sub)) || ''
  const [transferring, setTransferring] = useState(false)
  const [{ data, loading, error }, reload] = useLoad(() => wsApi.members(ws), [ws])
  const [adding, setAdding] = useState(false)
  const [removing, setRemoving] = useState(null)
  const [msg, setMsg] = useState('')
  const [rowError, setRowError] = useState('')
  const setRole = (m, role) => {
    setRowError('')
    wsApi.setMember(ws, m.principal_id, role).then(() => { setMsg(`${m.display_name} is now ${role}`); reload() })
      .catch(e => { setRowError(refusalText(e.message)); reload() })
  }
  const columns = [
    { key: 'display_name', label: 'Name', sortable: true, render: m => (
      <span className="cc-person"><span className="cc-avatar" aria-hidden="true">{String(m.display_name || m.principal_id || '?').trim().charAt(0).toUpperCase()}</span>
        <span className="cc-person-name">{m.display_name}</span>
        {m.display_name !== m.principal_id && <span className="cc-id">{m.principal_id}</span>}</span>) },
    { key: 'kind', label: 'Kind', sortable: true, render: m => <span className="cc-chip" data-testid={`kind-${m.principal_id}`}>{m.kind || '—'}</span> },
    { key: 'ws_role', label: 'Role', sortable: true, render: m => <RoleCell m={m} canManage={canManage} onRole={setRole} /> },
    { key: 'via', label: 'Via', render: m => (m.via ? <span className="cc-chip quiet cc-id" title={`Held through ${m.via}`}>{m.via}</span> : <span className="cc-chip quiet">direct</span>) },
    ...(canManage ? [{ key: '_actions', label: '', align: 'right', render: m => { if (m.via) return null
      const r = removeControl(m)
      return <button type="button" className="cc-remove" disabled={r.disabled} title={r.reason || undefined} data-testid={`remove-${m.principal_id}`}
        onClick={e => { e.stopPropagation(); setRemoving(m) }}>Remove</button> } }] : []),
  ]
  const targets = transferTargets(data, self)
  const options = (principals || []).filter(p => p.kind === 'user' || p.kind === 'group')
    .filter(p => !(data || []).some(m => m.principal_id === p.id && !m.via))
    .map(p => ({ value: p.id, label: `${p.display_name}${p.kind === 'group' ? ' (group)' : ''}` }))
  return (
    <div className="space-y-3" data-testid="members-panel">
      <Status text={msg} />
      {rowError && <Alert>{rowError}</Alert>}
      <p className="cc-text-meta cc-dt-legend" data-testid="members-role-legend">A person gets at most the role their organization role allows; a role above it is disabled in that row's list, with the reason as its tooltip. A stored role above the limit shows as capped.</p>
      <DataTable roomy columns={columns} rows={data} rowKey={m => `${m.principal_id}-${m.via || ''}`} loading={loading} error={error}
        search={{ placeholder: 'Search members…', fields: ['display_name', 'principal_id'] }}
        filters={[{ key: 'ws_role', label: 'Role', options: [{ value: 'admin', label: 'admin' }, { value: 'operator', label: 'operator' }, { value: 'viewer', label: 'viewer' }] }]}
        defaultSort={{ key: 'display_name', dir: 'asc' }}
        empty={{ title: 'No members yet', body: canManage ? 'Add users or groups to this workspace.' : undefined }}
        actions={canManage && <span className="flex gap-2">
          <button type="button" className="cc-btn" data-testid="transfer-ownership" onClick={() => setTransferring(true)}>Transfer ownership</button>
          <button type="button" className="cc-btn primary" data-testid="add-member" onClick={() => setAdding(true)}>+ Add member</button></span>} />
      {adding && (
        <CreateDialog title="Add member" submitLabel="Add"
          fields={[
            principals
              ? { name: 'principal', label: 'User or group', type: 'select', required: true, options }
              : { name: 'principal', label: 'User or group id', type: 'text', required: true, placeholder: 'username or grp_…',
                  validate: v => (/^[A-Za-z0-9_.@-]{1,64}$/.test(v.trim()) ? null : 'Enter a username or a group id') },
            { name: 'ws_role', label: 'Role', type: 'select', required: true, default: 'operator',
              options: ['admin', 'operator', 'viewer'].map(r => ({ value: r, label: `${r}: ${ROLE_HELP[r]}` })),
              help: 'A person gets at most the role their organization role allows; the server refuses a higher one.' },
          ]}
          onSubmit={v => wsApi.setMember(ws, v.principal.trim(), v.ws_role)}
          onClose={out => { setAdding(false); if (out) { setMsg('Member added'); reload() } }} />
      )}
      {transferring && (
        <CreateDialog title="Transfer ownership" submitLabel="Transfer"
          note={targets.some(t => t.disabled) ? `Not available: ${targets.filter(t => t.disabled).map(t => `${t.label} (${t.reason})`).join('; ')}` : undefined}
          fields={[{ name: 'to_principal', label: 'New owner', type: 'select', required: true,
            options: targets.filter(t => !t.disabled).map(t => ({ value: t.value, label: t.label })),
            help: stepsDown(data, self) ? 'They become the workspace admin; you become an operator.' : 'They become the workspace admin.' }]}
          onSubmit={v => accountApi.transferOwnership(ws, v.to_principal).catch(e => { throw new Error(refusalText(e.message)) })}
          onClose={out => { setTransferring(false); if (out) { setMsg(replicasMessage(out, 'Ownership transferred')); reload() } }} />
      )}
      {canDelete && <DangerZone workspace={workspace} onDelete={confirm => accountApi.deleteWorkspace(ws, confirm)}
        onDone={out => { setMsg(replicasMessage(out, 'Workspace deleted')); onDeleted && onDeleted(out) }} />}
      {removing && (
        <ConfirmDialog title="Remove member" danger confirmLabel="Remove"
          body={<>Remove <b>{removing.display_name}</b> from this workspace? Their tokens for it stop working.</>}
          onConfirm={() => wsApi.removeMember(ws, removing.principal_id)}
          onClose={out => { setRemoving(null); if (out) { setMsg(replicasMessage(out, 'Removed on all proxies')); reload() } }} />
      )}
    </div>
  )
}

// ---- Tokens ----

function lifetimeDays(t) {
  const a = Date.parse(t.created_at)
  const b = Date.parse(t.expires_at)
  return Number.isFinite(a) && Number.isFinite(b) ? Math.max(1, Math.round((b - a) / 86_400_000)) : null
}

// The token just created: shown once, masked until Show, with the four client snippets (spec 7.6).
export function NewToken({ created, proxyUrl, onRevokeOld, onDismiss }) {
  const [tab, setTab] = useState('claude-code')
  const [shown, setShown] = useState(false)
  const url = proxyUrl || ''
  const viaProxy = snippets(url || 'http://<proxy-host>:8760', created.token)
  const list = viaProxy.length ? [...viaProxy, ...embeddedSnippets(typeof window !== 'undefined' ? window.location.origin : '')] : []
  const cur = list.find(s => s.id === tab) || list[0]
  const masked = s => s.replaceAll(created.token, maskSecret(created.token))
  return (
    <section className="rounded-lg border border-amber-500/30 bg-amber-500/5 p-4 space-y-3" data-testid="new-token">
      <div className="flex items-start justify-between gap-4">
        <p className="text-sm text-amber-200">New token “{created.name}” — copy it now, it is not shown again.</p>
        <button type="button" className="text-gray-500 hover:text-gray-300 text-xs" onClick={onDismiss} aria-label="Dismiss">&#10005;</button>
      </div>
      <CopyField value={created.token} secret label="Token" testid="new-token-value" />
      {!url && <p className="text-[11px] text-amber-300">The proxy's public URL is not set: an org admin sets it in Account › Settings. The snippets use a placeholder.</p>}
      {list.length === 0 ? <Alert>Snippets are unavailable for this value.</Alert> : (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2 text-[11px]">
            <span className="text-gray-500">Connect a client (through the proxy, or embedded in your app):</span>
            {list.map(s => (
              <button key={s.id} type="button" onClick={() => setTab(s.id)} data-testid={`snippet-${s.id}`}
                className={`px-2 py-1 rounded-full border font-mono ${s.id === cur.id ? 'border-cyan-400/50 bg-cyan-500/15 text-cyan-200' : 'border-white/10 text-gray-400 hover:text-gray-200'}`}>
                {s.label}
              </button>
            ))}
            <button type="button" className={LINK_BTN} onClick={() => setShown(x => !x)}>{shown ? 'Hide token' : 'Show token'}</button>
          </div>
          <CopyField value={cur.text} display={shown ? cur.text : masked(cur.text)} multiline testid="snippet" />
        </div>
      )}
      {onRevokeOld && (
        <div className="flex items-center gap-2 text-xs">
          <span className="text-gray-400">Rotated from “{onRevokeOld.name}”.</span>
          <button type="button" className={DANGER_BTN} onClick={onRevokeOld.run}>Revoke the old token</button>
        </div>
      )}
    </section>
  )
}

// mine: my tokens (create, rotate, revoke) with, for workspace admins, a switch to every token of the workspace;
// all: every token of the workspace (the Account console), revoke only.
export function TokensPanel({ ws, summary, canManage, all = false, defaults }) {
  const bumpTokens = useStore(s => s.bumpTokens)
  const [everyone, setEveryone] = useState(all)
  const [{ data, loading, error }, reload] = useLoad(() => (everyone ? wsApi.allTokens(ws) : wsApi.myTokens(ws)), [ws, everyone])
  const [creating, setCreating] = useState(null)  // {name, days} prefilled (rotate) or {}
  const [created, setCreated] = useState(null)
  const [rotatedFrom, setRotatedFrom] = useState(null)
  const [revoking, setRevoking] = useState(null)
  const [msg, setMsg] = useState('')
  const now = Date.now()
  const rows = (data || []).map(t => ({ ...t, status: tokenStatus(t, now) }))
  const defDays = Number((defaults && defaults.token_default_days) ?? (summary && summary.token_default_days)) || 90
  const maxDays = Number((defaults && defaults.token_max_days) ?? (summary && summary.token_max_days)) || 365
  const changed = () => { reload(); bumpTokens() }
  const columns = [
    { key: 'name', label: 'Name', sortable: true },
    { key: 'prefix', label: 'Prefix', render: t => <span className="font-mono text-gray-400">{t.prefix}</span> },
    ...(everyone ? [{ key: 'principal_id', label: 'Owner', sortable: true }] : []),
    { key: 'created_at', label: 'Created', sortable: true, render: t => day(t.created_at) },
    { key: 'last_used_at', label: 'Last used', sortable: true, render: t => day(t.last_used_at) },
    { key: 'expires_at', label: 'Expires', sortable: true, render: t => day(t.expires_at) },
    { key: 'status', label: 'Status', sortable: true, render: t => <StatusBadge status={t.status} /> },
    { key: '_actions', label: '', align: 'right', render: t => (
      <span className="flex justify-end gap-3">
        {!all && !everyone && t.status === 'expiring' && (
          <button type="button" className={LINK_BTN} onClick={() => setCreating({ name: t.name, days: Math.min(maxDays, lifetimeDays(t) || defDays), from: t })}>Rotate</button>)}
        {(t.status === 'active' || t.status === 'expiring') && (
          <button type="button" className={DANGER_BTN} onClick={() => setRevoking(t)}>Revoke</button>)}
      </span>) },
  ]
  return (
    <div className="space-y-4" data-testid="tokens-panel">
      <LocalTokensNote />
      {!all && <ProfileMapping ws={ws} canManage={canManage} />}
      {created && (
        <NewToken created={created} proxyUrl={summary && summary.proxy_public_url}
          onDismiss={() => { setCreated(null); setRotatedFrom(null) }}
          onRevokeOld={rotatedFrom && { name: rotatedFrom.name, run: () => setRevoking(rotatedFrom) }} />
      )}
      <Status text={msg} />
      <div className="flex items-center gap-3">
        <h2 className="text-sm font-semibold text-gray-200">{everyone ? 'Tokens in this workspace' : 'My tokens'}</h2>
        {!all && canManage && (
          <label className="flex items-center gap-1.5 text-[11px] text-gray-500">
            <input type="checkbox" checked={everyone} onChange={e => setEveryone(e.target.checked)} /> Show every member's tokens
          </label>
        )}
      </div>
      <DataTable columns={columns} rows={rows} rowKey="token_id" loading={loading} error={error} testid="tokens-table"
        search={{ placeholder: 'Search tokens…', fields: ['name', 'prefix', 'principal_id'] }}
        filters={[{ key: 'status', label: 'Status', options: ['active', 'expiring', 'expired', 'revoked'].map(s => ({ value: s, label: s })) }]}
        defaultSort={{ key: 'created_at', dir: 'desc' }}
        empty={{ title: 'No tokens yet', body: all ? undefined : 'Create a token to connect Claude Code or an SDK client through the proxy.',
          action: all ? undefined : { label: '+ Create token', onClick: () => setCreating({}) } }}
        actions={!all && <button type="button" className={BTN} onClick={() => setCreating({})}>+ Create token</button>} />
      {creating && (
        <CreateDialog title={creating.from ? 'Rotate token' : 'Create token'} submitLabel={creating.from ? 'Create new token' : 'Create'}
          note="At most 20 active tokens per member and workspace."
          values={{ name: creating.name, expires_days: creating.days }}
          fields={[
            { name: 'name', label: 'Name', type: 'text', required: true, placeholder: 'laptop',
              validate: v => (v.trim().length > 64 ? 'Name must be at most 64 characters' : null) },
            { name: 'expires_days', label: 'Lifetime (days)', type: 'number', required: true, default: defDays, min: 1, max: maxDays,
              help: `Default ${defDays} days, at most ${maxDays}.` },
          ]}
          onSubmit={v => wsApi.createToken(ws, { name: v.name.trim(), expires_days: Number(v.expires_days) })
            .then(d => ({ ...d, name: v.name.trim() }))}
          onClose={out => {
            const from = creating.from
            setCreating(null)
            if (out && out.token) { setCreated(out); setRotatedFrom(from || null); setMsg(''); changed() }
          }} />
      )}
      {revoking && (
        <ConfirmDialog title="Revoke token" danger confirmLabel="Revoke"
          body={<>Revoke <b>{revoking.name}</b> (<span className="font-mono">{revoking.prefix}</span>)? Clients using it are refused on every proxy.</>}
          onConfirm={() => (all ? accountApi.revokeToken(revoking.token_id) : wsApi.revokeToken(ws, revoking.token_id))}
          onClose={out => {
            const was = revoking
            setRevoking(null)
            if (out) {
              setMsg(replicasMessage(out))
              if (rotatedFrom && was.token_id === rotatedFrom.token_id) setRotatedFrom(null)
              changed()
            }
          }} />
      )}
    </div>
  )
}

// ---- Bound catalogs ----

// bindings: [{catalog, name?, access}]; nodes: the catalog tree (names, schemas); canEdit: the Account console.
export function BindingsPanel({ ws, bindings, runsSchemaId, nodes, canEdit, onChanged }) {
  const [binding, setBinding] = useState(false)
  const [unbinding, setUnbinding] = useState(null)
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')
  const byId = new Map((nodes || []).map(n => [n.id, n]))
  const runsCatalog = runsSchemaId && byId.get(runsSchemaId) ? byId.get(runsSchemaId).parent : null
  const rows = (bindings || []).map(b => ({ ...b, name: b.name || (byId.get(b.catalog) || {}).name || b.catalog }))
  const setAccess = (b, access) => {
    setErr('')
    accountApi.bind(ws, b.catalog, access).then(() => { setMsg(`${b.name} is now ${access.replace('_', ' ')}`); onChanged && onChanged() })
      .catch(e => setErr(e.message))
  }
  const columns = [
    { key: 'name', label: 'Catalog', sortable: true, render: b => (
      <span><span className="text-gray-200">{b.name}</span><span className="ml-2 text-gray-600 font-mono">{b.catalog}</span></span>) },
    { key: 'access', label: 'Access', sortable: true, render: b => (canEdit
      ? <select aria-label={`Access to ${b.catalog}`} value={b.access} onChange={e => setAccess(b, e.target.value)}
          className="bg-white/5 border border-white/10 rounded px-1 py-0.5 text-xs text-gray-200">
          <option value="read_write">read/write</option><option value="read_only">read only</option>
        </select>
      : (b.access === 'read_only' ? 'read only' : 'read/write')) },
    { key: 'runs', label: 'Runs land here', render: b => (b.catalog === runsCatalog
      ? <span className="text-cyan-300">{(byId.get(runsSchemaId) || {}).name || runsSchemaId}</span> : '') },
    ...(canEdit ? [{ key: '_actions', label: '', align: 'right', render: b => (
      <button type="button" className={DANGER_BTN} onClick={() => setUnbinding(b)}>Unbind</button>) }] : []),
  ]
  const unbound = (nodes || []).filter(n => n.kind === 'catalog' && !rows.some(b => b.catalog === n.id))
  return (
    <div className="space-y-3" data-testid="bindings-panel">
      <Status text={msg} />
      {err && <Alert>{err}</Alert>}
      <DataTable columns={columns} rows={rows} rowKey="catalog" defaultSort={{ key: 'name', dir: 'asc' }}
        empty={{ title: 'No catalogs bound', body: canEdit ? 'Bind a catalog so the workspace can read and record runs.' : 'Ask an org admin to bind a catalog.' }}
        actions={canEdit && <button type="button" className={BTN} onClick={() => setBinding(true)}>+ Bind catalog</button>} />
      {binding && (
        <CreateDialog title="Bind catalog" submitLabel="Bind"
          fields={[
            { name: 'catalog', label: 'Catalog', type: 'select', required: true, options: unbound.map(n => ({ value: n.id, label: n.name })) },
            { name: 'access', label: 'Access', type: 'select', required: true, default: 'read_write',
              options: [{ value: 'read_write', label: 'read/write' }, { value: 'read_only', label: 'read only' }] },
          ]}
          onSubmit={v => accountApi.bind(ws, v.catalog, v.access)}
          onClose={out => { setBinding(false); if (out) { setMsg('Catalog bound'); onChanged && onChanged() } }} />
      )}
      {unbinding && (
        <ConfirmDialog title="Unbind catalog" danger confirmLabel="Unbind"
          body={<>Unbind <b>{unbinding.name}</b>? Members of this workspace stop reaching it through the workspace.</>}
          onConfirm={() => accountApi.unbind(ws, unbinding.catalog)}
          onClose={out => { setUnbinding(null); if (out) { setMsg('Catalog unbound'); onChanged && onChanged() } }} />
      )}
    </div>
  )
}
