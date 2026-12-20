import { Link } from 'react-router-dom'
import StatTile from '../../components/ds/StatTile'
import DataTable from '../../components/ds/DataTable'
import useLoad from '../../components/ds/useLoad'
import { apiFetch } from '../../api'
import { useStore } from '../../store'
import { decisionCounts, decisionOf } from '../../ds/auditLog'
import { privacyModel } from '../../ds/settingsView'

const NEEDS_AUDIT = 'Needs the audit privilege (admin role)'

async function readAudit() {
  const r = await apiFetch('/api/audit?limit=500')
  if (r.status === 403) { const e = new Error(NEEDS_AUDIT); e.denied = true; throw e }
  if (!r.ok) throw new Error(`HTTP ${r.status}`)
  const d = await r.json()
  return Array.isArray(d) ? d : []
}

// Posture tiles: content storage, vault key, retention, audit decisions. Only figures the backend reports.
export function PostureTiles({ storage, compliance, audit }) {
  const p = privacyModel(storage, compliance)
  const d = audit ? decisionCounts(audit) : null
  return (
    <div className="grid grid-cols-2 lg:grid-cols-4 gap-3" data-testid="posture-tiles">
      <StatTile label="Content storage" value={p.storage === 'on' ? `On (${p.protection})` : p.storage === 'off' ? 'Off' : 'Unknown'}
        sub={`Mode: Standard${p.rows != null ? ` · ${p.rows.toLocaleString()} stored rows` : ''}`}
        guide={{ answers: 'Whether text is kept, and how it is protected.', watch: 'On without a vault key: originals cannot be restored.',
          action: { label: 'Open content privacy', to: '/settings/privacy' }, healthy: p.storage === 'off' }} />
      <StatTile label="Vault key" value={p.keySet == null ? 'Unknown' : p.keySet ? 'Set' : 'Not set'}
        sub="CC_ENCRYPTION_KEY (never shown)"
        guide={{ answers: 'Whether stored PII can be restored by an authorised person.', watch: 'Not set while rows are stored.',
          action: { label: 'See where it is set', to: '/settings/configuration' }, healthy: p.keySet === true || p.storage === 'off' }} />
      <StatTile label="Retention" value="Needs data" sub="No retention setting exists; purge is manual"
        guide={{ answers: 'How long stored data is kept.', watch: 'Data kept longer than policy allows.',
          action: { label: 'Open configuration', to: '/settings/configuration' } }} />
      <StatTile label="Audit decisions" value={d ? `${d.denied} denied` : 'Needs data'}
        sub={d ? `${d.applied} applied · ${d.failed} failed (last ${audit.length})` : 'Audit trail not readable for your role'}
        guide={{ answers: 'Writes that were applied, refused or failed.', watch: 'Denied writes from the same person.',
          action: { label: 'Search the audit trail', to: '#audit-search' }, healthy: d != null && d.denied === 0 && d.failed === 0 }} />
    </div>
  )
}

// Audit search over GET /api/audit: who / what / when / decision. Disabled with the reason when the role lacks `audit`.
export function AuditSearch({ rows, error, loading }) {
  const rowsOut = (rows || []).map(a => ({ ...a, decision_label: decisionOf(a)?.label || '—' }))
  return (
    <section id="audit-search" className="space-y-2" data-testid="audit-search">
      <h3 className="text-sm font-bold text-gray-200">Audit trail</h3>
      {error ? (
        <p className="text-xs text-gray-500 font-mono" data-testid="audit-denied">Audit search is unavailable: {error}</p>
      ) : (
        <DataTable rows={rowsOut} loading={loading} rowKey="id" columns={[
          { key: 'timestamp', label: 'When', sortable: true, render: a => a.timestamp ? new Date(a.timestamp).toLocaleString() : '' },
          { key: 'actor', label: 'Who', sortable: true },
          { key: 'action', label: 'What', sortable: true, render: a => <span className="font-mono">{a.action}{a.resource_id ? ` ${a.resource_id}` : ''}</span> },
          { key: 'decision_label', label: 'Decision', sortable: true },
          { key: 'detail', label: 'Reason', render: a => <span className="text-gray-400">{a.detail || '—'}</span> }]}
          search={{ placeholder: 'Search who, what, reason…', fields: ['actor', 'action', 'resource_id', 'detail', 'decision_label'] }}
          filters={[{ key: 'decision_label', label: 'Decision', options: ['Applied', 'Denied', 'Failed'].map(v => ({ value: v, label: v })) }]}
          defaultSort={{ key: 'timestamp', dir: 'desc' }} empty={{ title: 'Nothing audited yet' }} />
      )}
      <p className="text-[10px] font-mono text-gray-500">Setting changes only: <Link to="/settings/audit/changes" className="text-cyan-300 hover:underline">open the change log →</Link></p>
    </section>
  )
}

// Loads the audit trail once; admins only (others see the reason, no request is made).
export function useAuditTrail() {
  const isAdmin = useStore(s => s.user?.role === 'admin')
  const [{ data, loading, error }] = useLoad(() => (isAdmin ? readAudit() : Promise.reject(new Error(NEEDS_AUDIT))), [isAdmin])
  return { rows: data, loading, error }
}
