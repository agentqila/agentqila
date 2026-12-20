import DataTable from '../../components/ds/DataTable'
import StatusBadge from '../../components/ds/StatusBadge'
import useLoad from '../../components/ds/useLoad'
import { BTN } from '../workspace/panels'
import { accountApi } from '../../workspaceApi'
import { AccountGate, PageHeader } from './common'
import { NOTE, ageText, replicaRows, summary } from '../../ds/dataplane'

// Account › Data plane (C3 R3 scale-out): the proxy replicas that share this database, whether each is live and ready,
// the policy snapshot versions it has seen, its sync numbers and its key fingerprints (8 hex, never a key). Org admins
// only (the API answers 403 to anyone else). Read-only: nothing here changes a replica.
export default function DataPlane() {
  const [{ data, loading, error }, reload] = useLoad(() => accountApi.dataplane(), [])
  const rows = replicaRows(data)
  const columns = [
    { key: 'short', label: 'Replica', sortable: true, render: r => <span className="font-mono" title={r.replica_id}>{r.short}</span> },
    { key: 'state', label: 'State', sortable: true, render: r => <StatusBadge status={r.badge.status} label={r.badge.label} /> },
    { key: 'heartbeat_age_s', label: 'Heartbeat', sortable: true, render: r => ageText(r.heartbeat_age_s) },
    { key: 'versions', label: 'Snapshot versions', render: r => <span className="font-mono">{r.versions}</span> },
    { key: 'last_sync_age_s', label: 'Last sync', sortable: true, render: r => ageText(r.last_sync_age_s) },
    { key: 'sync_lag_ms', label: 'Lag (ms)', align: 'right', sortable: true, render: r => Number(r.sync_lag_ms || 0).toLocaleString() },
    { key: 'sync_errors', label: 'Sync errors', align: 'right', sortable: true, render: r => Number(r.sync_errors || 0).toLocaleString() },
    { key: 'keys', label: 'Key fingerprints', render: r => (
      <span className="font-mono text-[11px]">{r.keys}{r.mismatch && <span className="block text-red-300">{r.mismatch}</span>}</span>) },
  ]
  return (
    <AccountGate>
      <div className="space-y-4" data-testid="account-dataplane">
        <PageHeader title="Data plane">
          <button type="button" className={BTN} onClick={reload}>Refresh</button>
        </PageHeader>
        <p className="text-xs text-gray-400" data-testid="dataplane-summary">{summary(data)}</p>
        <DataTable rows={rows} rowKey="replica_id" loading={loading} error={error} columns={columns}
          defaultSort={{ key: 'short', dir: 'asc' }} empty={{ title: 'No replica has reported yet' }} />
        <p className="text-[11px] text-gray-500">{NOTE}</p>
      </div>
    </AccountGate>
  )
}
