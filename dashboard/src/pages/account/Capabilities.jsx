import { Fragment, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import InfoTip from '../../components/ds/InfoTip'
import useLoad from '../../components/ds/useLoad'
import useScopedList from '../../components/ds/useScopedList'
import { RowChips, RowScopeFilters, useScopeFilter } from '../../components/ds/ScopeFilters'
import { filterActive } from '../../ds/scopeFilter'
import Alert from '../../components/ds/Alert'
import { BTN } from '../workspace/panels'
import { accountApi, r1Api } from '../../workspaceApi'
import { isScopeChange } from '../../api'
import { wsPath } from '../../shell'
import { AccountGate, PageHeader } from './common'
import { TOKEN_REF_HELP, capabilityRows, configBody, freshnessBadge, secondsOptions, statusLines, tokenRefProblem,
  urlProblem } from '../../ds/capmesh'
import { pollWhileVisible } from '../../ds/polling'

// Account > CapMesh registry: which CapMesh registry this organization follows, how fresh it is, and the
// capabilities it brought in as catalog assets. CapMesh never authorizes a call: AgentQila decides every one,
// and a CapMesh suspension is a deny in observe and enforce (docs/capmesh-integration.md).
const INPUT = 'w-full bg-white/5 border border-white/10 rounded px-2 py-1 text-sm text-gray-200 focus:outline-none focus:border-cyan-500/40'
const SELECT = 'bg-gray-900 border border-white/10 rounded px-2 py-1 text-sm text-gray-200'
const SECTION = 'rounded-lg border border-white/5 p-4 space-y-3'

function Field({ id, label, help, children }) {
  return (
    <div className="grid grid-cols-[11rem_1fr] gap-3 items-start">
      <label htmlFor={id} className="text-xs text-gray-400 pt-1.5">{label}{help ? <> <InfoTip label={`About ${label}`}>{help}</InfoTip></> : null}</label>
      <div className="min-w-0">{children}</div>
    </div>
  )
}

function Settings({ registry, options, onSaved }) {
  const blank = { url: '', token_ref: '', capmesh_org: '', interval_s: options.default_interval, max_stale_s: options.default_max_stale,
    enabled: false, allow_degraded: false, mappings: [] }
  const [v, setV] = useState(registry ? { ...registry, mappings: registry.mappings || [] } : blank)
  const [err, setErr] = useState('')
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState(false)
  const [{ data: nodes }] = useLoad(() => r1Api.tree(), [])
  const [{ data: departments }] = useLoad(() => accountApi.departments(), [])
  const namespaces = (nodes || []).filter(n => n.kind === 'namespace')
  const set = k => e => setV(x => ({ ...x, [k]: e.target.type === 'checkbox' ? e.target.checked : e.target.value }))
  const setMap = (i, k) => e => setV(x => ({ ...x, mappings: x.mappings.map((m, j) => j === i ? { ...m, [k]: e.target.value } : m) }))
  const problem = urlProblem(v.url) || tokenRefProblem(v.token_ref) || (!String(v.capmesh_org || '').trim() ? 'The CapMesh organization is required' : '')
  const save = async e => {
    e.preventDefault()
    setBusy(true); setErr(''); setMsg('')
    try {
      await accountApi.putCapmesh(configBody(v, registry ? registry.version : undefined))
      setMsg('Saved. The worker follows the CapMesh registry; press Sync now to read it immediately.')
      onSaved()
    } catch (x) {
      if (!isScopeChange(x)) setErr(x.status === 409 ? 'Someone else changed the CapMesh registry settings: reload and try again' : (x.message || 'failed'))
    } finally { setBusy(false) }
  }
  return (
    <form className={SECTION} onSubmit={save} data-testid="capmesh-settings">
      <h2 className="text-sm font-bold text-gray-200">CapMesh registry settings</h2>
      <Field id="cm-url" label="CapMesh registry URL" help="CapMesh's REST base URL. Checked by the outbound guard: never link-local or metadata; in shared mode no private address unless the sidecar opt-in is set.">
        <input id="cm-url" className={INPUT} value={v.url} onChange={set('url')} placeholder="https://capmesh.example" autoComplete="off" />
      </Field>
      <Field id="cm-token" label="Token reference" help={TOKEN_REF_HELP}>
        <input id="cm-token" className={INPUT} value={v.token_ref} onChange={set('token_ref')} placeholder="env:CC_CAPMESH_TOKEN" autoComplete="off" spellCheck={false} />
        <div className="mt-1 cc-text-label text-gray-500">env:NAME or file:/path, never the token</div>
      </Field>
      <Field id="cm-org" label="CapMesh organization" help="The CapMesh org whose capabilities this organization consumes; others are skipped.">
        <input id="cm-org" className={INPUT} value={v.capmesh_org} onChange={set('capmesh_org')} autoComplete="off" />
      </Field>
      <div className="flex flex-wrap items-center gap-4">
        <label className="text-xs text-gray-400">Poll interval <select aria-label="Poll interval" className={SELECT} value={v.interval_s} onChange={set('interval_s')}>
          {secondsOptions(options.intervals).map(o => <option key={o.value} value={o.value}>{o.label}</option>)}</select></label>
        <label className="text-xs text-gray-400">Staleness limit <select aria-label="Staleness limit" className={SELECT} value={v.max_stale_s} onChange={set('max_stale_s')}>
          {secondsOptions(options.max_stale).map(o => <option key={o.value} value={o.value}>{o.label}</option>)}</select></label>
        <label className="text-xs text-gray-300 flex items-center gap-1"><input type="checkbox" role="switch" checked={!!v.enabled} onChange={set('enabled')} /> Enabled</label>
        <label className="text-xs text-gray-300 flex items-center gap-1"><input type="checkbox" checked={!!v.allow_degraded} onChange={set('allow_degraded')} /> Allow degraded (flagged)</label>
      </div>
      <div className="space-y-1">
        <div className="text-xs text-gray-400">Namespace mapping <InfoTip label="About the mapping">Each CapMesh namespace is a department's registry boundary. Map it to the catalog namespace (and department) that holds its capabilities; unmapped namespaces are skipped.</InfoTip></div>
        {v.mappings.map((m, i) => (
          <div key={i} className="flex flex-wrap items-center gap-2">
            <input aria-label="CapMesh namespace" className={`${INPUT} max-w-[10rem]`} value={m.capmesh_namespace || ''} onChange={setMap(i, 'capmesh_namespace')} placeholder="security" />
            <select aria-label="Catalog namespace" className={SELECT} value={m.namespace_id || ''} onChange={setMap(i, 'namespace_id')}>
              <option value="">Catalog namespace…</option>
              {namespaces.map(n => <option key={n.id} value={n.id}>{n.name}</option>)}
            </select>
            <select aria-label="Department" className={SELECT} value={m.department_id || ''} onChange={setMap(i, 'department_id')}>
              <option value="">No department</option>
              {(departments || []).map(d => <option key={d.department_id} value={d.department_id}>{d.name}</option>)}
            </select>
            <button type="button" className="cc-text-label text-red-300" onClick={() => setV(x => ({ ...x, mappings: x.mappings.filter((_, j) => j !== i) }))}>Remove</button>
          </div>
        ))}
        <button type="button" className="cc-text-label text-cyan-300" onClick={() => setV(x => ({ ...x, mappings: [...x.mappings, { capmesh_namespace: '', namespace_id: '', department_id: '' }] }))}>Add a mapping</button>
      </div>
      {problem && <p className="cc-text-label text-amber-300">{problem}</p>}
      {err && <Alert>{err}</Alert>}
      {msg && <p className="text-emerald-300 text-xs" role="status">{msg}</p>}
      <button type="submit" className={BTN} disabled={busy || !!problem}>Save</button>
    </form>
  )
}

function StatusPanel({ status, onSync, syncing, note }) {
  const b = freshnessBadge(status)
  return (
    <section className={SECTION} data-testid="capmesh-status">
      <div className="flex items-center justify-between gap-3">
        <h2 className="text-sm font-bold text-gray-200">Status</h2>
        <span className={`text-xs ${b.cls}`} data-testid="capmesh-freshness" title={b.text}>{b.icon} {b.text.split(':')[0]}</span>
      </div>
      <dl className="grid grid-cols-[8rem_1fr] gap-x-3 gap-y-1 text-xs">
        {statusLines(status).map(l => <Fragment key={l.label}><dt className="text-gray-500">{l.label}</dt><dd className="text-gray-200 font-mono truncate">{l.value}</dd></Fragment>)}
      </dl>
      <div className="flex items-center gap-3">
        <button type="button" className={BTN} disabled={!status || syncing} onClick={onSync} data-testid="capmesh-sync">{syncing ? 'Syncing…' : 'Sync now'}</button>
        {note && <span className="text-xs text-gray-400" role="status">{note}</span>}
      </div>
    </section>
  )
}

function UsedBy({ row }) {
  const [apps, setApps] = useState(null)
  if (!row.used_by) return <span className="text-gray-500">{row.used_text}</span>
  return apps === null
    ? <button type="button" className="text-cyan-300" onClick={() => accountApi.capmeshUsedBy(row.asset_id).then(d => setApps(d.applications || []), () => setApps([]))}>{row.used_text}</button>
    : <span className="flex flex-col">{apps.map(a => <Link key={a.application_id} className="text-cyan-300 hover:underline"
        to={`${wsPath(a.workspace_id, '/connect/applications')}?application=${encodeURIComponent(a.application_id)}`}>{a.name}</Link>)}</span>
}

function CapabilityTable({ view, filtered }) {
  const rows = capabilityRows(view)
  if (!rows.length) return <p className="text-xs text-gray-500" data-testid="capmesh-empty">{filtered ? 'No CapMesh capabilities match this department filter. Clear it to see them all.' : 'No CapMesh capabilities yet.'}</p>
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-xs text-gray-300" data-testid="capmesh-capabilities">
        <thead><tr className="text-left text-gray-500"><th className="py-1 pr-3">Name</th><th className="pr-3">Kind</th><th className="pr-3">Version</th>
          <th className="pr-3">Department</th><th className="pr-3">Status</th><th className="pr-3">Evaluation</th><th className="pr-3">Source</th><th>Use lists</th></tr></thead>
        <tbody>{rows.map(r => (
          <tr key={r.key} className="border-t border-white/5 align-top" data-state={r.state.state}>
            <td className="py-1 pr-3 font-mono whitespace-nowrap">{r.name}</td>
            <td className="pr-3 whitespace-nowrap">{r.kind}</td>
            <td className="pr-3 font-mono">{r.version}</td>
            <td className="pr-3"><RowChips scope={r.scope} dimension="department" /></td>
            <td className={`pr-3 ${r.state.cls}`}><span aria-hidden="true">{r.state.icon}</span> {r.state.text}</td>
            <td className="pr-3 text-gray-400 whitespace-nowrap">{r.evaluation}</td>
            <td className="pr-3 font-mono text-gray-400 truncate max-w-[14rem]" title={r.source}>{r.source}</td>
            <td><UsedBy row={r} /></td>
          </tr>))}</tbody>
      </table>
    </div>
  )
}

function CapabilitiesPage() {
  const [{ data: cfg, error: cfgErr }, reloadCfg] = useLoad(() => accountApi.capmesh(), [])
  const { filter, set: setScope } = useScopeFilter()
  const { data: view, error, loading: viewLoading, settling, reload } = useScopedList(query => accountApi.capmeshCapabilities(query), filter)
  const [syncing, setSyncing] = useState(false)
  const [note, setNote] = useState('')
  useEffect(() => {
    // the status panel's freshness; the worker follows the feed; paused while the tab is hidden
    return pollWhileVisible(() => reload(), 15000, { immediate: false })
  }, [])
  const sync = async () => {
    setSyncing(true); setNote('')
    try {
      const out = await accountApi.syncCapmesh()
      setNote(out.outcome === 'ok' ? `Synchronised: generation ${out.generation}, ${out.changed || 0} changed` : `Sync failed: ${out.error_code || out.outcome}`)
    } catch (x) { if (!isScopeChange(x)) setNote(x.status === 409 ? 'A sync is already running' : (x.message || 'failed')) } finally { setSyncing(false); reload() }
  }
  return (
    <div className="space-y-4 max-w-5xl" data-testid="account-capabilities">
      <PageHeader title="CapMesh registry" />
      <p className="text-xs text-gray-400">Capabilities discovered, approved and evaluated in a CapMesh registry, as catalog assets <InfoTip label="What CapMesh does here">CapMesh decides registry questions (approval, evaluation, suspension). AgentQila still authorizes every call: an application uses a capability only through its use list, and a CapMesh suspension denies it in observe and enforce.</InfoTip></p>
      {(cfgErr || error) && <Alert>{cfgErr || error}</Alert>}
      {cfg && <Settings key={cfg.registry ? cfg.registry.version : 'new'} registry={cfg.registry} options={cfg.options} onSaved={() => { reloadCfg(); reload() }} />}
      {view && <StatusPanel status={view.status} onSync={sync} syncing={syncing} note={note} />}
      {view && <RowScopeFilters options={view.scope_options} loading={viewLoading} filter={filter} onChange={setScope} dimensions={['department']} noun="capabilities" />}
      {view && <div aria-busy={settling}><CapabilityTable view={view} filtered={filterActive(filter)} /></div>}
    </div>
  )
}

export default function Capabilities() {
  return <AccountGate><CapabilitiesPage /></AccountGate>
}
