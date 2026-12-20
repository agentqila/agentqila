import { useState } from 'react'
import DataTable from '../../components/ds/DataTable'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import StatusBadge from '../../components/ds/StatusBadge'
import useLoad from '../../components/ds/useLoad'
import { tokenStatus } from '../../ds/badges'
import { day } from '../workspace/panels'
import { accountApi, replicasMessage } from '../../workspaceApi'
import { AccountGate, PageHeader } from './common'
import LocalTokensNote from '../../components/ds/LocalTokensNote'
import LevelChip from '../../components/ds/LevelChip'
import OwnerChip from '../../components/ds/OwnerChip'
import Alert from '../../components/ds/Alert'
import { ownerSortText, unownedCount, unownedLine } from '../../ds/ownerChip'

function TokensTable() {
  const [{ data, loading, error }, reload] = useLoad(() => Promise.all([accountApi.tokens(), accountApi.workspaces().catch(() => [])]), [])
  const [revoking, setRevoking] = useState(null)
  const [msg, setMsg] = useState('')
  const [tokens, wss] = data || [[], []]
  const wsName = new Map(wss.map(w => [w.id, w.name]))
  const now = Date.now()
  const rows = tokens.map(t => ({ ...t, status: tokenStatus(t, now), workspace_name: wsName.get(t.workspace_id) || t.workspace_id, ownerText: ownerSortText(t.owner_chip) }))
  const unowned = unownedLine(unownedCount(tokens.map(t => t.owner_chip)), 'service-account token')
  const columns = [
    { key: 'name', label: 'Name', sortable: true },
    { key: 'prefix', label: 'Prefix', render: t => <span className="font-mono text-gray-400">{t.prefix}</span> },
    { key: 'level', label: 'Level', render: () => <LevelChip level="workspace" /> },  // a token is issued in one workspace
    { key: 'workspace_name', label: 'Workspace', sortable: true },
    { key: 'principal_id', label: 'Holder', sortable: true },
    { key: 'ownerText', label: 'Role / owner', sortable: true, render: t => <OwnerChip chip={t.owner_chip} /> },
    { key: 'created_at', label: 'Created', sortable: true, render: t => day(t.created_at) },
    { key: 'last_used_at', label: 'Last used', sortable: true, render: t => day(t.last_used_at) },
    { key: 'expires_at', label: 'Expires', sortable: true, render: t => day(t.expires_at) },
    { key: 'status', label: 'Status', sortable: true, render: t => <StatusBadge status={t.status} /> },
    { key: '_a', label: '', align: 'right', render: t => ((t.status === 'active' || t.status === 'expiring') &&
      <button type="button" className="text-[11px] font-mono text-red-300" onClick={() => setRevoking(t)}>Revoke</button>) },
  ]
  return (
    <div className="space-y-4" data-testid="account-tokens">
      <PageHeader title="Tokens" />
      <LocalTokensNote />
      {unowned ? <Alert tone="warn" testid="tokens-unowned">{unowned} Open Identity to name an owner for each service account.</Alert> : null}
      {msg && <p className="text-xs text-emerald-300" role="status" data-testid="action-status">{msg}</p>}
      <DataTable columns={columns} rows={rows} rowKey="token_id" loading={loading} error={error}
        search={{ placeholder: 'Search tokens…', fields: ['name', 'prefix', 'principal_id', 'workspace_name'] }}
        filters={[
          { key: 'status', label: 'Status', options: ['active', 'expiring', 'expired', 'revoked'].map(s => ({ value: s, label: s })) },
          { key: 'workspace_id', label: 'Workspace', options: wss.map(w => ({ value: w.id, label: w.name })) },
        ]}
        defaultSort={{ key: 'created_at', dir: 'desc' }} empty={{ title: 'No workspace tokens yet' }} />
      {revoking && (
        <ConfirmDialog title="Revoke token" danger confirmLabel="Revoke"
          body={<>Revoke <b>{revoking.name}</b> of <b>{revoking.principal_id}</b> in <b>{revoking.workspace_name}</b>? Clients using it are refused on every proxy.</>}
          onConfirm={() => accountApi.revokeToken(revoking.token_id)}
          onClose={out => { setRevoking(null); if (out) { setMsg(replicasMessage(out)); reload() } }} />
      )}
    </div>
  )
}

export default function Tokens() {
  return <AccountGate><TokensTable /></AccountGate>
}
