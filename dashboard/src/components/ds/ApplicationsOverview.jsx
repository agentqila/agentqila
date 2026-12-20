import React, { useState } from 'react'
import DataTable from './DataTable'
import ConfirmDialog from './ConfirmDialog'
import { applicationRows, pendingProposals, fmtSpend, fmtWhen, APPROVE_EXPLAIN, DISMISS_EXPLAIN } from '../../ds/applicationsView'

// Pending proposals: frameworks an SDK process reported that no application covers yet. Admins approve or dismiss.
export function ProposalsBanner({ proposals, canAct, onApprove, onDismiss, busy }) {
  const pending = pendingProposals(proposals)
  const [confirm, setConfirm] = useState(null)
  if (!pending.length) return null
  return <section className="rounded border border-amber-400/40 bg-amber-400/5 p-3 space-y-2" data-testid="application-proposals" aria-label="Pending application proposals">
    <h4 className="text-sm font-bold text-amber-200">{pending.length} pending {pending.length === 1 ? 'proposal' : 'proposals'}</h4>
    <p className="text-xs text-gray-300">The SDK detected these frameworks running without a registered application. Nothing is registered until a workspace administrator approves it. {APPROVE_EXPLAIN}</p>
    <ul className="space-y-1">{pending.map(p => <li key={p.name} className="flex flex-wrap items-center gap-2 text-sm" data-testid={`proposal-${p.name}`}>
      <span className="font-mono text-gray-100">{p.name}</span>
      <span className="text-xs text-gray-400">framework {p.framework}{p.sdk_version ? ` (SDK ${p.sdk_version})` : ''} · seen {p.seen_count} {p.seen_count === 1 ? 'time' : 'times'} · last {fmtWhen(p.last_seen)}</span>
      {canAct ? <>
        <button className="rounded border border-cyan-400/40 px-2 py-0.5 text-xs text-cyan-300 disabled:opacity-40" disabled={busy} onClick={() => setConfirm({ kind: 'approve', p })}>Approve</button>
        <button className="rounded border border-white/30 px-2 py-0.5 text-xs text-gray-200 disabled:opacity-40" disabled={busy} onClick={() => setConfirm({ kind: 'dismiss', p })}>Dismiss</button></> : null}
    </li>)}</ul>
    {canAct ? null : <p className="text-xs text-gray-400">A workspace administrator approves or dismisses proposals.</p>}
    {confirm ? <ConfirmDialog title={`${confirm.kind === 'approve' ? 'Approve' : 'Dismiss'} ${confirm.p.name}?`}
      body={confirm.kind === 'approve' ? APPROVE_EXPLAIN : DISMISS_EXPLAIN} confirmLabel={confirm.kind === 'approve' ? 'Approve' : 'Dismiss'}
      onConfirm={() => (confirm.kind === 'approve' ? onApprove : onDismiss)(confirm.p.name)} onClose={() => setConfirm(null)} /> : null}
  </section>
}

// The applications of the workspace with what they did: runs, last use, spend, requests and registered agents.
export default function ApplicationsOverview({ apps, onOpen, selectedId, create }) {
  const rows = applicationRows(apps)
  const columns = [
    { key: 'name', label: 'Name', sortable: true, render: r => <button type="button" className="text-cyan-300 underline text-left" aria-current={r.id === selectedId ? 'true' : undefined} onClick={() => onOpen(r.app)}>{r.name}</button> },
    { key: 'environment', label: 'Environment', sortable: true },
    { key: 'status', label: 'Status', sortable: true },
    { key: 'runs', label: 'Runs (top-level)', sortable: true, align: 'right' },
    { key: 'last_used', label: 'Last used', sortable: true, render: r => <span className="whitespace-nowrap">{fmtWhen(r.last_used)}</span> },
    { key: 'cost_usd', label: 'Spend (priced usage)', sortable: true, align: 'right', render: r => fmtSpend(r.cost_usd) },
    { key: 'requests', label: 'Requests (all agents)', sortable: true, align: 'right' },
    { key: 'agents_count', label: 'Agents', sortable: true, align: 'right' },
  ]
  return <div data-testid="applications-overview">
    <DataTable testid="applications" rowKey="id" columns={columns} rows={rows} defaultSort={{ key: 'last_used', dir: 'desc' }}
      empty={{ title: 'No applications in this workspace yet', body: 'Register one below, or run an SDK-instrumented agent: the framework it detects appears here as a proposal for an administrator to approve.', ...(create ? { action: create } : {}) }} />
  </div>
}
