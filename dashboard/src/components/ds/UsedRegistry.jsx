import { useMemo, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import DataTable from './DataTable'
import InfoTip from './InfoTip'
import Alert from './Alert'
import useLoad from './useLoad'
import { useStore } from '../../store'
import { catalogApi } from '../../workspaceApi'
import { KIND_LABELS, KIND_OPTIONS, callsText, costText, filterFromSearch, filterHref, filterPills, filterRows, lastSeenText, nodeFromSearch,
  ownerChip, rowActions, statusChip, trafficNote, REGISTRY_NOTE } from '../../ds/registryView'
import { explorerPath } from '../../ds/explorer'

// "What my agents use" (Context catalog > Browse): the names the proxy saw agents call, and the registrations that cover them. Rust
// decides every status, count and percentage (GET /api/catalog/registry); this page words them and calls the existing writes.

const SELECT = 'rounded border border-white/20 bg-[#0b1220] px-2 py-1 text-xs text-gray-200'
const BTN = 'rounded border border-white/20 px-2 py-1 text-xs text-gray-200 hover:bg-white/10 disabled:opacity-50 disabled:cursor-not-allowed'
const TONE = { ok: 'text-emerald-300 border-emerald-400/40', warn: 'text-amber-300 border-amber-400/40', muted: 'text-gray-300 border-white/20', bad: 'text-red-300 border-red-400/40' }

function Chip({ chip, testid }) {
  return <span data-testid={testid} title={chip.title || ''} className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 cc-text-meta ${TONE[chip.tone] || TONE.muted}`}>
    <span aria-hidden="true">{chip.icon}</span>{chip.text}</span>
}

function RowButtons({ row, isAdmin, ns, onDone }) {
  const [busy, setBusy] = useState('')
  const [err, setErr] = useState('')
  const actions = rowActions(row, { isAdmin, registerNamespace: ns })
  const run = async (a) => {
    setBusy(a.id); setErr('')
    try { await catalogApi.registryWrite(a.request); onDone() } catch (e) { setErr(e && e.message ? String(e.message) : 'The change failed.') } finally { setBusy('') }
  }
  if (!actions.length) return null
  return <span className="inline-flex flex-wrap items-center gap-1">
    {actions.map((a) => <button key={a.id} type="button" className={BTN} disabled={!a.enabled || !!busy} title={a.enabled ? '' : a.reason}
      aria-describedby={a.enabled ? undefined : `why-${row.kind}-${row.name}-${a.id}`} data-testid={`registry-${a.id}-${row.name}`} onClick={() => a.enabled && run(a)}>
      {busy === a.id ? `${a.label}…` : a.label}</button>)}
    {actions.filter((a) => !a.enabled && a.reason).map((a) => <span key={a.id} id={`why-${row.kind}-${row.name}-${a.id}`} className="sr-only">{a.label} is off: {a.reason}</span>)}
    {err ? <span role="alert" className="cc-text-meta text-amber-300">{err}</span> : null}
  </span>
}

export default function UsedRegistry({ base = '/context-catalog' }) {
  const [params, setParams] = useSearchParams()
  const filter = filterFromSearch(`?${params.toString()}`)
  const [kind, setKind] = useState('')
  const node = nodeFromSearch(`?${params.toString()}`)
  const [{ data, loading, error }, reload] = useLoad(() => catalogApi.registry(kind, node), [kind, node])
  const isAdmin = useStore((s) => (s.user && s.user.role === 'admin') || (s.catalogContext && s.catalogContext.role === 'admin') || false)
  const rows = useMemo(() => filterRows(data && data.rows, filter).map((r) => ({ ...r, key: `${r.kind}:${r.name}` })), [data, filter])
  const setFilter = (v) => { const p = new URLSearchParams(params); if (v === 'all') p.delete('filter'); else p.set('filter', v); setParams(p, { replace: true }) }
  const note = trafficNote(data)
  const columns = [
    { key: 'name', label: 'Name', sortable: true, render: (r) => <span className="inline-flex flex-wrap items-center gap-2 min-w-0">
      {r.asset_id ? <Link className="font-mono text-cyan-300 hover:underline break-all" to={explorerPath(base, r.asset_id)}>{r.name}</Link> : <span className="font-mono text-gray-100 break-all">{r.name}</span>}
      {r.is_new ? <Chip testid={`registry-new-${r.name}`} chip={{ icon: '★', text: 'new', tone: 'ok', title: 'First seen in the last 7 days' }} /> : null}
      {r.withheld ? <Chip chip={{ icon: '■', text: 'Withheld', tone: 'bad', title: 'Quarantined: the gate withholds it' }} /> : null}</span> },
    { key: 'kind', label: 'Kind', sortable: true, render: (r) => KIND_LABELS[r.kind] || r.kind },
    { key: 'calls', label: 'Calls (30d)', sortable: true, align: 'right', render: (r) => callsText(r.calls) },
    { key: 'last_seen_s', label: 'Last seen', sortable: true, render: (r) => lastSeenText(r) },
    { key: 'cost_usd', label: 'Cost (30d)', sortable: true, align: 'right', render: (r) => <span title={data && data.cost_basis}>{costText(r.cost_usd)}</span> },
    { key: 'status', label: 'Status', sortable: true, render: (r) => <Chip testid={`registry-status-${r.name}`} chip={statusChip(r)} /> },
    { key: 'owner', label: 'Owner', render: (r) => (ownerChip(r) ? <Chip testid={`registry-noowner-${r.name}`} chip={ownerChip(r)} /> : <span className="text-gray-200">{r.owner || (r.status === 'shadow' ? '—' : 'not readable')}</span>) },
    { key: 'actions', label: 'Actions', render: (r) => <RowButtons row={r} isAdmin={isAdmin} ns={data && data.register_namespace} onDone={reload} /> },
  ]
  return <div className="space-y-4" data-testid="agents-use">
    <header className="space-y-1">
      <div className="flex items-center gap-2"><h2 className="text-base font-bold text-white">What my agents use</h2>
        <InfoTip label="About what my agents use">Every tool, MCP server and agent the proxy saw in the last {(data && data.window_days) || 30} days, and whether it is registered. Nothing here is entered by hand. Tool cost is the share of the model turn that proposed each call.</InfoTip></div>
      <p className="cc-text-label text-gray-400">Seen in traffic, registered or not.</p>
    </header>
    <div className="flex flex-wrap items-end gap-3">
      <div role="group" aria-label="Filter" className="flex flex-wrap gap-1.5" data-testid="registry-filter">
        {filterPills(data && data.filter_counts, data && data.filters).map((o) => <button key={o.value} type="button" aria-pressed={filter === o.value} data-testid={`registry-filter-${o.value}`}
          onClick={() => setFilter(o.value)} className={`rounded-full border px-3 py-0.5 cc-text-meta ${filter === o.value ? 'border-cyan-400/60 bg-cyan-400/10 text-cyan-200' : 'border-white/20 text-gray-300 hover:bg-white/10'}`}>{o.label}</button>)}
      </div>
      <label className="cc-text-label text-gray-400">Kind <select className={SELECT} value={kind} onChange={(e) => setKind(e.target.value)} data-testid="registry-kind">
        {KIND_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}</select></label>
      <span className="cc-text-meta text-gray-500 font-mono" aria-live="polite">{data ? `${rows.length} of ${(data.rows || []).length} shown` : ''}</span>
    </div>
    {error ? <Alert>{error}</Alert> : null}
    {note ? <p className="cc-text-label text-gray-400" data-testid="registry-traffic-note">{note}</p> : null}
    <DataTable testid="registry" rows={rows} rowKey="key" loading={loading && !data} columns={columns} defaultSort={{ key: 'calls', dir: 'desc' }}
      empty={{ title: 'Nothing seen yet', body: 'Once an agent calls a tool through the proxy it appears here, registered or not.' }} />
    <p className="cc-text-label text-gray-400" data-testid="registry-note">{REGISTRY_NOTE}</p>
  </div>
}
