import { useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import DataTable from '../../components/ds/DataTable'
import StatusBadge from '../../components/ds/StatusBadge'
import EmptyState from '../../components/ds/EmptyState'
import useLoad from '../../components/ds/useLoad'
import { BTN } from '../workspace/panels'
import { accountApi } from '../../workspaceApi'
import {
  HOST_BADGE, PLACEMENTS, TAMPER_NOTE, TTL_RANGE, changeNotice, formFromRuntime, formProblem, hostRows, hostsSummary, leaseText,
  placementLabel, runtimePatch, ttlText,
} from '../../ds/runtime'
import Alert from '../../components/ds/Alert'

const INPUT = 'w-40 bg-white/5 border border-white/10 rounded px-2 py-1.5 text-sm text-gray-200 focus:outline-none focus:border-cyan-500/40'
const SECTION = 'glass-card p-4 space-y-3'

// Account › Workspace › Runtime (C3 R3 embedded SDK): where apps may run the SDK, how long a policy bundle lives, the
// largest budget lease, and the hosts that have connected. Org admins only (the API says 403 to anyone else).
function Settings({ ws, rt, onSaved }) {
  const [form, setForm] = useState(() => formFromRuntime(rt))
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const [msg, setMsg] = useState('')
  const problem = formProblem(form)
  const patch = problem ? {} : runtimePatch(rt, form)
  const dirty = Object.keys(patch).length > 0
  const set = k => e => { setMsg(''); setForm(f => ({ ...f, [k]: e.target.value })) }
  const save = async e => {
    e.preventDefault()
    setBusy(true)
    setErr('')
    try {
      await accountApi.setRuntime(ws, patch)
      setMsg(changeNotice(patch))
      onSaved()
    } catch (x) {
      setErr(x.message)
    } finally {
      setBusy(false)
    }
  }
  return (
    <form className={SECTION} onSubmit={save} data-testid="runtime-settings">
      <h3 className="text-xs font-semibold text-gray-300">Placement</h3>
      <fieldset className="space-y-2">
        <legend className="sr-only">Where apps may run the SDK</legend>
        {PLACEMENTS.map(p => (
          <label key={p.value} className="flex items-start gap-2 text-xs cursor-pointer">
            <input type="radio" name="placement" value={p.value} checked={form.placement === p.value}
              onChange={set('placement')} className="mt-0.5" data-testid={`placement-${p.value}`} />
            <span><span className="text-gray-200">{p.label}</span><span className="block text-[11px] text-gray-500">{p.line}</span></span>
          </label>
        ))}
      </fieldset>
      <p className="text-[11px] text-amber-300/80" data-testid="tamper-note">{TAMPER_NOTE}</p>
      <div className="grid grid-cols-[14rem_1fr] gap-3 items-start text-xs">
        <label htmlFor="rt-ttl" className="text-gray-400 pt-1.5">Policy bundle lifetime (seconds)</label>
        <div>
          <input id="rt-ttl" className={INPUT} inputMode="numeric" value={form.bundle_ttl_s} onChange={set('bundle_ttl_s')} />
          <p className="mt-1 text-[11px] text-gray-500">{TTL_RANGE[0]} to {TTL_RANGE[1]}. Rule changes and revocations reach a running app within about 15 seconds; the lifetime bounds how long an app keeps working if the control plane is unreachable (now {ttlText(rt.bundle_ttl_s)}).</p>
        </div>
        <label htmlFor="rt-lease" className="text-gray-400 pt-1.5">Largest budget lease (USD)</label>
        <div>
          <input id="rt-lease" className={INPUT} inputMode="decimal" value={form.max_lease_usd} onChange={set('max_lease_usd')} />
          <p className="mt-1 text-[11px] text-gray-500">A lease is 10% of what is left of the budget, never more than this (now {leaseText(rt.max_lease_micros)}). An active lease counts as spent until it is settled, and a lease nobody settles is charged in full.</p>
        </div>
      </div>
      {problem && <Alert>{problem}</Alert>}
      {err && <Alert>{err}</Alert>}
      {msg && <p className="text-xs text-emerald-300" role="status" data-testid="action-status">{msg}</p>}
      <div className="flex items-center gap-3">
        <button type="submit" className={BTN} disabled={busy || !dirty || !!problem} data-testid="runtime-save">Save</button>
        {rt.updated_at && <span className="text-[11px] text-gray-600">Last changed {String(rt.updated_at).slice(0, 10)} by {rt.updated_by}</span>}
      </div>
    </form>
  )
}

function Hosts({ ws }) {
  const [{ data, loading, error }, reload] = useLoad(() => accountApi.runtimeHosts(ws), [ws])
  const rows = hostRows(data)
  const columns = [
    { key: 'short', label: 'Host', render: h => <span className="font-mono text-xs text-gray-300" title={h.host_id}>{h.short}</span> },
    { key: 'principal_id', label: 'Principal', render: h => <span className="font-mono text-xs">{h.principal_id}</span> },
    { key: 'sdk', label: 'SDK', sortable: true },
    { key: 'bundle_version', label: 'Policy v', align: 'right', sortable: true },
    { key: 'last_seen', label: 'Last seen', sortable: true, render: h => h.seen },
    { key: 'records', label: 'Records', align: 'right', sortable: true, render: h => h.records.toLocaleString() },
    { key: 'refused', label: 'Refused', align: 'right', render: h => h.refused.toLocaleString() },
    { key: 'dropped', label: 'Dropped', align: 'right', render: h => h.dropped.toLocaleString() },
    { key: 'leases', label: 'Leases', align: 'right' },
    { key: 'state', label: 'State', render: h => <StatusBadge {...HOST_BADGE[h.state]} /> },
  ]
  return (
    <div className="space-y-2" data-testid="runtime-hosts">
      <div className="flex items-center justify-between">
        <h3 className="text-xs font-semibold text-gray-300">Embedded hosts</h3>
        <button type="button" className="text-[11px] font-mono text-cyan-300 hover:text-cyan-200" onClick={reload}>Refresh</button>
      </div>
      <p className="text-[11px] text-gray-500">{hostsSummary(rows)} <InfoTip label="About hosts">A host is one running process of an app; it is listed from its first policy fetch.</InfoTip></p>
      <DataTable columns={columns} rows={rows} rowKey="id" loading={loading} error={error} testid="hosts-table" pageSize={25}
        empty={{ title: 'No embedded hosts', body: 'Run an app with the SDK and a token of this workspace; it appears here on its first call.' }} />
    </div>
  )
}

export default function RuntimePanel({ ws }) {
  const [{ data: rt, loading, error }, reload] = useLoad(() => accountApi.runtime(ws), [ws])
  if (error) return <EmptyState title="Embedded runtime is not available" body={error} />
  if (loading && !rt) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  if (!rt) return null
  return (
    <div className="space-y-4 max-w-4xl" data-testid="account-ws-runtime">
      <p className="text-xs text-gray-400">Placement is <b className="text-gray-200">{placementLabel(rt.placement)}</b>. <InfoTip label="Embedded runs">Embedded runs are off unless an org admin turns them on here, per workspace.</InfoTip></p>
      <Settings key={`${rt.placement}/${rt.bundle_ttl_s}/${rt.max_lease_micros}`} ws={ws} rt={rt} onSaved={reload} />
      <Hosts ws={ws} />
    </div>
  )
}
