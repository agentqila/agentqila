import { useState } from 'react'
import DataTable from '../../components/ds/DataTable'
import CreateDialog from '../../components/ds/CreateDialog'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import EmptyState from '../../components/ds/EmptyState'
import useLoad from '../../components/ds/useLoad'
import { BTN, day } from '../workspace/panels'
import { reasonText } from '../../ds/toolAccess'
import { mirrorLabels, mirrorText } from '../../ds/connectors'
import { accountApi, catalogApi, r1Api, replicasMessage } from '../../workspaceApi'

// Pieces shared by the explorer's node and asset pages. Nothing here decides access: every flag shown is the
// server's (Rust's) answer.

const LINK_BTN = 'text-[11px] font-mono text-red-300 hover:text-red-200'

// A read whose 404 is an answer ("not found, or not visible to you"), not an error.
export function orNotFound(p) {
  return p.catch(e => {
    if (e && e.status === 404) return { notFound: true }
    throw e
  })
}

export function NotFound() {
  return <EmptyState testid="explorer-not-found" title="Not found, or not visible to you"
    body="It does not exist, or your access does not reach it." />
}

export function Status({ text }) {
  return text ? <p className="text-xs text-emerald-300" role="status" data-testid="action-status">{text}</p> : null
}

export function usd(v) {
  return v === undefined || v === null ? '—' : `$${Number(v || 0).toFixed(2)}`
}

// Where my privilege comes from, in words (R1's effective answer; in a workspace the ws_decide reason too).
function sourceText(effective) {
  const s = (effective && effective.source) || {}
  if (s.kind === 'grant') return `grant on ${s.on}`
  if (s.kind === 'role_admin') return 'admin role'
  if (s.kind === 'local' || s.kind === 'local_mode') return 'local mode'
  return s.kind ? String(s.kind).replace(/_/g, ' ') : 'local mode'
}

const ALLOWED_REASONS = { grant: '', org_admin: 'org admin', role_admin: 'admin role', local_mode: 'local mode', admin: 'admin' }

// "My access": the privilege chip and its reason (spec 6.2), from the node or asset answer's effective / access.
export function AccessChip({ effective, access }) {
  const privilege = effective && effective.privilege
  const reason = access && access.reason
  const extra = reason && Object.hasOwn(ALLOWED_REASONS, reason) ? ALLOWED_REASONS[reason] : (reason ? reasonText(reason) : '')
  return (
    <span className="text-xs text-gray-400" data-testid="my-access">
      <span className={`badge ${privilege ? 'badge-info' : 'badge-neutral'} text-[10px] mr-1`}>{privilege || 'none'}</span>
      {privilege && <span className="text-gray-500">from {sourceText(effective)}{effective.capped ? ' (capped)' : ''}</span>}
      {extra && <span className="text-gray-500"> · {extra}</span>}
    </span>
  )
}

// "mirrored from Databricks · owner <owner> · <time>" on a node or asset a connector owns (the server sends `mirror` only for those),
// and its labels as chips. Nothing for a hand-made node.
export function MirrorBadge({ mirror }) {
  const text = mirrorText(mirror)
  if (!text) return null
  return <span className="rounded border border-cyan-500/20 px-1.5 text-[10px] text-cyan-200 font-mono" data-testid="mirror-badge">{text}</span>
}

export function LabelChips({ labels }) {
  const list = mirrorLabels({ labels })
  if (list.length === 0) return null
  return (
    <span className="inline-flex flex-wrap gap-1" data-testid="mirror-labels">
      {list.map(l => <span key={l} className="badge badge-neutral text-[10px]">{l}</span>)}
    </span>
  )
}

export function ReadOnlyChip() {
  return <span className="rounded border border-white/10 px-1.5 text-[10px] text-gray-400 font-mono" data-testid="binding-read-only">read only</span>
}

// Summary tiles: schemas (catalog / org), runs, spend this month, advisory budget (schema).
export function Tiles({ summary, testidPrefix = 'summary' }) {
  if (!summary) return null
  return (
    <dl className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-xs" data-testid={`${testidPrefix}-tiles`}>
      {summary.namespaces !== undefined && <div><dt className="text-gray-500">Schemas</dt><dd className="text-gray-200">{summary.namespaces}</dd></div>}
      <div><dt className="text-gray-500">Runs</dt><dd className="text-gray-200" data-testid={`${testidPrefix}-runs`}>{summary.runs}</dd></div>
      <div><dt className="text-gray-500">Spend this month</dt><dd className="text-gray-200">{usd(summary.month_usd)}</dd></div>
      {summary.budget_usd !== undefined && <div><dt className="text-gray-500">Budget (advisory)</dt><dd className="text-gray-200">{summary.budget_usd == null ? '—' : usd(summary.budget_usd)}</dd></div>}
    </dl>
  )
}

function principalChoices(ws) {
  if (ws) return accountApi.principals().then(ps => ps.filter(p => p.status !== 'disabled').map(p => ({ value: p.id, label: p.kind === 'group' ? `grp: ${p.display_name}` : p.display_name })))
  return r1Api.users().then(us => us.map(u => ({ value: u.username, label: u.username })))
}

// The people and groups a grant can name (admins only; the server decides each write). [] while loading or on failure.
export function usePrincipalChoices(ws, isAdmin) {
  const [{ data }] = useLoad(() => (isAdmin ? principalChoices(ws).catch(() => []) : []), [isAdmin, ws])
  return data || []
}

// The Grant and Revoke dialogs (R1's routes) of the Permissions table, shared with the Namespaces console's Access tab.
// `granting`: show the grant dialog; `revoking`: a grant row ({principal, scope, scope_name, privilege}) to revoke, or null.
// onGranted / onRevoked get the answer, or nothing when the dialog was cancelled.
export function GrantDialogs({ nodeId, choices, granting, revoking, onGranted, onRevoked }) {
  const list = choices || []
  return (
    <>
      {granting && (
        <CreateDialog title="Grant" submitLabel="Grant" fields={[
          list.length
            ? { name: 'principal', label: 'User or group', type: 'select', required: true, options: list }
            : { name: 'principal', label: 'User or group', type: 'text', required: true },
          { name: 'privilege', label: 'Privilege', type: 'select', required: true, default: 'read',
            options: ['browse', 'read', 'content', 'manage'].map(p => ({ value: p, label: p })) }]}
          onSubmit={v => r1Api.setGrant(String(v.principal).trim(), nodeId, v.privilege)}
          onClose={onGranted} />
      )}
      {revoking && (
        <ConfirmDialog title="Revoke grant" danger confirmLabel="Revoke"
          body={<>Revoke <b>{revoking.privilege}</b> on <b>{revoking.scope_name || revoking.scope}</b> from <b>{revoking.principal}</b>?</>}
          onConfirm={() => r1Api.revokeGrant(revoking.principal, revoking.scope)}
          onClose={onRevoked} />
      )}
    </>
  )
}

// The Permissions tab (spec 6.2): every grant on the node and its ancestors with the node it is held on
// (GET /api/catalog/nodes/{id}/grants; shown only when the server answered can_manage). Org admins grant and revoke
// through R1's routes; the server decides each write.
export function Permissions({ nodeId, ws, isAdmin, note }) {
  const [{ data, loading, error }, reload] = useLoad(() => catalogApi.grants(nodeId), [nodeId])
  const list = usePrincipalChoices(ws, isAdmin)
  const [granting, setGranting] = useState(false)
  const [revoking, setRevoking] = useState(null)
  const [msg, setMsg] = useState('')
  const held = g => `${g.scope_name || g.scope}${g.inherited ? ' (inherited)' : ''}`
  const columns = [
    { key: 'principal', label: 'Principal', sortable: true, render: g => <span className="font-mono text-gray-200">{g.principal}</span> },
    { key: 'principal_kind', label: 'Kind', sortable: true },
    { key: 'privilege', label: 'Privilege', sortable: true },
    { key: 'scope_name', label: 'Held on', sortable: true, render: held },
    { key: 'granted_by', label: 'By' },
    { key: 'granted_at', label: 'When', sortable: true, render: g => day(g.granted_at) },
    ...(isAdmin ? [{ key: '_a', label: '', align: 'right', render: g => (
      <button type="button" className={LINK_BTN} onClick={e => { e.stopPropagation(); setRevoking(g) }}>Revoke</button>) }] : []),
  ]
  return (
    <div className="space-y-3" data-testid="explorer-permissions">
      {note && <p className="text-[11px] text-gray-500">{note}</p>}
      <Status text={msg} />
      <DataTable rows={data} loading={loading} error={error} rowKey={g => `${g.principal}-${g.scope}`} columns={columns}
        search={{ placeholder: 'Search grants…', fields: ['principal', 'scope_name', 'privilege'] }}
        defaultSort={{ key: 'principal', dir: 'asc' }} empty={{ title: 'No grants on this node or above it' }}
        actions={isAdmin && <button type="button" className={BTN} onClick={() => setGranting(true)}>+ Grant</button>} />
      <GrantDialogs nodeId={nodeId} choices={list} granting={granting} revoking={revoking}
        onGranted={out => { setGranting(false); if (out) { setMsg('Granted'); reload() } }}
        onRevoked={out => { setRevoking(null); if (out) { setMsg(out.replicas ? replicasMessage(out) : 'Revoked'); reload() } }} />
    </div>
  )
}
