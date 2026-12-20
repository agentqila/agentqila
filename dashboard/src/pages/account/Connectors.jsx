import { useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import useLoad from '../../components/ds/useLoad'
import ConfirmDialog from '../../components/ds/ConfirmDialog'
import StatusBadge from '../../components/ds/StatusBadge'
import useTableFilter from '../../components/ds/TableFilter'
import { BTN } from '../workspace/panels'
import { accountApi } from '../../workspaceApi'
import { isScopeChange } from '../../api'
import { AccountGate, PageHeader } from './common'
import Alert from '../../components/ds/Alert'
import { DEADLINE_RANGE, DELETE_WARNING, INTERVAL_RANGE, SECRET_REF_HELP, ago, connectorStatus, countText, createBody,
  editPatch, hostProblem, noteList, rangeProblem, secretRefProblem, span, stamp, syncMessage } from '../../ds/connectors'

const INPUT = 'w-full bg-white/5 border border-white/10 rounded px-2 py-1.5 text-sm text-gray-200 focus:outline-none focus:border-cyan-500/40'
const SECTION = 'rounded-lg border border-white/5 p-4 space-y-3'
const LINK_DANGER = 'text-[11px] font-mono text-red-300 hover:text-red-200 disabled:opacity-50'

// A write or read with its own message and error line; a scope change is not an error.
function useAction() {
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  const run = async (fn, ok) => {
    setErr('')
    setBusy(true)
    try {
      const out = await fn()
      setMsg(typeof ok === 'function' ? ok(out) : ok)
      return out
    } catch (e) {
      if (!isScopeChange(e)) { setMsg(''); setErr(e.status === 409 ? 'A sync is already running for this connector' : (e.message || 'failed')) }
      return null
    } finally {
      setBusy(false)
    }
  }
  return { msg, err, busy, run }
}

function Notes({ a }) {
  return (
    <>
      {a.err && <Alert>{a.err}</Alert>}
      {a.msg && <p className="text-emerald-300 text-xs" role="status">{a.msg}</p>}
    </>
  )
}

function Field({ id, label, help, children }) {
  return (
    <div className="grid grid-cols-[14rem_1fr] gap-3 items-start">
      <label htmlFor={id} className="text-xs text-gray-400 pt-1.5">{label}{help && isLong(help) ? <> <InfoTip label={`About ${label}`}>{help}</InfoTip></> : null}</label>
      <div>{children}{help && !isLong(help) ? <div className="mt-1 text-[11px] text-gray-600">{help}</div> : null}</div>
    </div>
  )
}

function CreateForm({ onCreated }) {
  const [v, setV] = useState({ name: '', host: '', client_id: '', client_secret_ref: '', sync_interval_s: '', sync_deadline_s: '' })
  const [shown, setShown] = useState(false)
  const a = useAction()
  const set = k => e => setV(x => ({ ...x, [k]: e.target.value }))
  const problem = hostProblem(v.host) || secretRefProblem(v.client_secret_ref)
    || (v.sync_interval_s.trim() ? rangeProblem('Sync interval', v.sync_interval_s, INTERVAL_RANGE) : '')
    || (v.sync_deadline_s.trim() ? rangeProblem('Sync deadline', v.sync_deadline_s, DEADLINE_RANGE) : '')
  const ready = v.name.trim() && v.client_id.trim() && !problem
  if (!shown) return <button type="button" className={BTN} onClick={() => setShown(true)} data-testid="connector-add">Add a connector</button>
  return (
    <form className={SECTION} data-testid="connector-create" onSubmit={e => {
      e.preventDefault()
      a.run(() => accountApi.createConnector(createBody(v)), 'Connector created; the first sync runs shortly, or press Sync now').then(o => { if (o) onCreated() })
    }}>
      <h2 className="text-sm font-bold text-gray-200">Add a Databricks connector</h2>
      <p className="text-xs text-gray-400">What it mirrors <InfoTip label="What a connector mirrors">Mirrors a Databricks Unity Catalog metastore into a read-only catalog here: schemas, tables, views, volumes, models and functions, with their grants and tags as labels.</InfoTip></p>
      <Field id="cn-name" label="Name"><input id="cn-name" className={INPUT} value={v.name} onChange={set('name')} autoComplete="off" /></Field>
      <Field id="cn-host" label="Workspace host" help="https only, e.g. https://adb-1234567890.1.azuredatabricks.net">
        <input id="cn-host" className={INPUT} value={v.host} onChange={set('host')} autoComplete="off" placeholder="https://" />
      </Field>
      <Field id="cn-client" label="Client id" help="The OAuth client id of a Databricks service principal that can read the metastore.">
        <input id="cn-client" className={INPUT} value={v.client_id} onChange={set('client_id')} autoComplete="off" />
      </Field>
      <Field id="cn-secret" label="Client secret reference" help={SECRET_REF_HELP}>
        <input id="cn-secret" className={INPUT} value={v.client_secret_ref} onChange={set('client_secret_ref')} autoComplete="off"
          placeholder="env:CC_DBX_LAKE" />
      </Field>
      <Field id="cn-interval" label="Sync interval (seconds)" help={`Optional, ${INTERVAL_RANGE[0]} to ${INTERVAL_RANGE[1]}; default 300.`}>
        <input id="cn-interval" className={INPUT + ' max-w-[10rem]'} inputMode="numeric" value={v.sync_interval_s} onChange={set('sync_interval_s')} />
      </Field>
      <Field id="cn-deadline" label="Sync deadline (seconds)" help={`Optional, ${DEADLINE_RANGE[0]} to ${DEADLINE_RANGE[1]}; a sync that runs longer is stopped. Default 1800.`}>
        <input id="cn-deadline" className={INPUT + ' max-w-[10rem]'} inputMode="numeric" value={v.sync_deadline_s} onChange={set('sync_deadline_s')} />
      </Field>
      {(v.host || v.client_secret_ref) && problem && <p className="text-amber-300 text-xs">{problem}</p>}
      <Notes a={a} />
      <div className="flex gap-2">
        <button type="submit" className={BTN} disabled={!ready || a.busy}>{a.busy ? 'Creating…' : 'Create'}</button>
        <button type="button" className="px-3 py-1.5 rounded bg-white/5 text-gray-300 text-xs" onClick={() => setShown(false)}>Cancel</button>
      </div>
    </form>
  )
}

function EditForm({ c, onSaved, onClose }) {
  const [v, setV] = useState({ enabled: !!c.enabled, sync_interval_s: String(c.sync_interval_s), sync_deadline_s: String(c.sync_deadline_s) })
  const a = useAction()
  const patch = editPatch(c, v)
  const problem = rangeProblem('Sync interval', v.sync_interval_s, INTERVAL_RANGE) || rangeProblem('Sync deadline', v.sync_deadline_s, DEADLINE_RANGE)
  return (
    <form className="rounded border border-white/10 p-3 space-y-2" data-testid="connector-edit" onSubmit={e => {
      e.preventDefault()
      a.run(() => accountApi.updateConnector(c.connector_id, patch), 'Saved').then(o => { if (o) onSaved() })
    }}>
      <Field id={`en-${c.connector_id}`} label="Syncing">
        <input id={`en-${c.connector_id}`} type="checkbox" checked={v.enabled} onChange={e => setV(x => ({ ...x, enabled: e.target.checked }))} />
        <span className="ml-2 text-xs text-gray-300">enabled</span>
      </Field>
      <Field id={`iv-${c.connector_id}`} label="Sync interval (seconds)" help={`${INTERVAL_RANGE[0]} to ${INTERVAL_RANGE[1]}`}>
        <input id={`iv-${c.connector_id}`} className={INPUT + ' max-w-[10rem]'} inputMode="numeric" value={v.sync_interval_s}
          onChange={e => setV(x => ({ ...x, sync_interval_s: e.target.value }))} />
      </Field>
      <Field id={`dl-${c.connector_id}`} label="Sync deadline (seconds)" help={`${DEADLINE_RANGE[0]} to ${DEADLINE_RANGE[1]}`}>
        <input id={`dl-${c.connector_id}`} className={INPUT + ' max-w-[10rem]'} inputMode="numeric" value={v.sync_deadline_s}
          onChange={e => setV(x => ({ ...x, sync_deadline_s: e.target.value }))} />
      </Field>
      {problem && <p className="text-amber-300 text-xs">{problem}</p>}
      <Notes a={a} />
      <div className="flex gap-2">
        <button type="submit" className={BTN} disabled={a.busy || !!problem || Object.keys(patch).length === 0}>Save</button>
        <button type="button" className="px-3 py-1.5 rounded bg-white/5 text-gray-300 text-xs" onClick={onClose}>Close</button>
      </div>
    </form>
  )
}

function RunsTable({ id, refresh }) {
  const [{ data, loading, error }] = useLoad(() => accountApi.connectorRuns(id, 20), [id, refresh])
  if (error) return <Alert>Could not load runs: {error}</Alert>
  if (loading && !data) return <p className="text-xs text-cyan-400 font-mono animate-pulse">Loading runs…</p>
  const runs = data || []
  return (
    <div data-testid="connector-runs">
      <h3 className="text-xs font-semibold text-gray-400 mb-1">Recent runs</h3>
      {runs.length === 0 ? <p className="text-xs text-gray-600">No runs yet.</p> : (
        <div className="overflow-x-auto">
          <table className="w-full text-xs">
            <thead>
              <tr className="text-left text-gray-500">
                <th className="py-1 pr-3 font-normal">Started</th><th className="pr-3 font-normal">Outcome</th>
                <th className="pr-3 font-normal">Nodes</th><th className="pr-3 font-normal">Grants</th><th className="pr-3 font-normal">Labels</th>
                <th className="pr-3 font-normal">Skipped</th><th className="font-normal">Notes</th>
              </tr>
            </thead>
            <tbody>
              {runs.map(r => (
                <tr key={r.run_id} className="border-t border-white/5 align-top">
                  <td className="py-1 pr-3 text-gray-300 whitespace-nowrap">{stamp(r.started_at)}</td>
                  <td className="pr-3"><StatusBadge status={r.outcome} />{r.error_code && <span className="ml-1 font-mono text-gray-500">{r.error_code}</span>}</td>
                  <td className="pr-3 font-mono text-gray-400">{countText(r, 'nodes')}</td>
                  <td className="pr-3 font-mono text-gray-400">{countText(r, 'grants')}</td>
                  <td className="pr-3 font-mono text-gray-400">{countText(r, 'labels')}</td>
                  <td className="pr-3 text-gray-400">{r.nodes_skipped || 0}</td>
                  <td className="text-gray-500">{noteList(r.notes).map(n => `${n.note} ${n.count}`).join(', ') || '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className="mt-1 text-[11px] text-gray-600">Counts key <InfoTip label="How to read the counts">+added ~changed -removed. A skipped securable could not be mirrored; its reason is in the notes.</InfoTip></p>
    </div>
  )
}

function UnmatchedList({ id, refresh }) {
  const [{ data, loading, error }] = useLoad(() => accountApi.connectorUnmatched(id), [id, refresh])
  if (error) return <Alert>Could not load unmatched principals: {error}</Alert>
  if (loading && !data) return <p className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</p>
  const rows = (data && data.unmatched) || []
  return (
    <div data-testid="connector-unmatched">
      <h3 className="text-xs font-semibold text-gray-400 mb-1">Principals without a match</h3>
      <p className="text-[11px] text-gray-600 mb-1">Unmatched principals <InfoTip label="About unmatched principals">Databricks users, groups and service principals that hold grants but match no person here. Their grants are not mirrored until they match.</InfoTip></p>
      {rows.length === 0 ? <p className="text-xs text-gray-600">None.</p> : (
        <table className="w-full text-xs">
          <thead><tr className="text-left text-gray-500"><th className="py-1 pr-3 font-normal">Principal</th><th className="pr-3 font-normal">Kind</th>
            <th className="pr-3 font-normal">Grants</th><th className="font-normal">Reason</th></tr></thead>
          <tbody>
            {rows.map(u => (
              <tr key={u.principal} className="border-t border-white/5">
                <td className="py-1 pr-3 font-mono text-gray-200 break-all">{u.principal}</td>
                <td className="pr-3 text-gray-400">{String(u.kind || '').replace('_', ' ')}</td>
                <td className="pr-3 text-gray-400">{u.grant_count}</td>
                <td className="text-gray-400">{String(u.reason || '—').replace(/_/g, ' ')}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {data && data.truncated && <p className="mt-1 text-[11px] text-amber-300">Only the first rows are listed.</p>}
    </div>
  )
}

function ConnectorCard({ c, reload }) {
  const [open, setOpen] = useState(false)
  const [editing, setEditing] = useState(false)
  const [deleting, setDeleting] = useState(false)
  const [tick, setTick] = useState(0)
  const a = useAction()
  const status = connectorStatus(c)
  const sync = () => a.run(() => accountApi.syncConnector(c.connector_id), syncMessage).then(o => { if (o) { setTick(t => t + 1); reload() } })
  return (
    <section className={SECTION} data-testid="connector-card" data-connector={c.connector_id}>
      <div className="flex flex-wrap items-center gap-3">
        <h2 className="text-sm font-bold text-gray-200">{c.name}</h2>
        <StatusBadge status={status} />
        {!c.enabled && <span className="text-[11px] text-gray-500">syncing off</span>}
        {c.syncing && <span className="text-[11px] text-cyan-300 animate-pulse">syncing now…</span>}
        <span className="ml-auto flex items-center gap-3">
          <button type="button" className={BTN} onClick={sync} disabled={a.busy} data-testid="connector-sync">{a.busy ? 'Syncing…' : 'Sync now'}</button>
          <button type="button" className="text-[11px] font-mono text-cyan-300" onClick={() => setEditing(e => !e)}>{editing ? 'Close edit' : 'Edit'}</button>
          <button type="button" className={LINK_DANGER} onClick={() => setDeleting(true)} disabled={a.busy}>Delete</button>
        </span>
      </div>
      <dl className="grid grid-cols-[9rem_1fr] gap-x-4 gap-y-1 text-xs">
        <dt className="text-gray-500">Host</dt><dd className="text-gray-200 font-mono break-all">{c.host}</dd>
        <dt className="text-gray-500">Client id</dt><dd className="text-gray-200 font-mono break-all">{c.client_id}</dd>
        <dt className="text-gray-500">Secret reference</dt><dd className="text-gray-200 font-mono break-all">{c.client_secret_ref}</dd>
        <dt className="text-gray-500">Last sync</dt>
        <dd className="text-gray-200">{c.last_sync_at ? `${ago(c.last_sync_at)} (${stamp(c.last_sync_at)})` : 'never'}</dd>
        {c.last_error_code && status !== 'ok' && <><dt className="text-gray-500">Last error</dt><dd className="text-red-300 font-mono">{c.last_error_code}</dd></>}
        <dt className="text-gray-500">Schedule</dt>
        <dd className="text-gray-200">every {span(c.sync_interval_s)}, stopped after {span(c.sync_deadline_s)}{c.enabled && c.next_sync_at ? `; next about ${stamp(c.next_sync_at)}` : ''}</dd>
        <dt className="text-gray-500">Mirrored catalog</dt><dd className="text-gray-200 font-mono">{c.catalog_id}</dd>
      </dl>
      <Notes a={a} />
      {editing && <EditForm c={c} onSaved={() => { setEditing(false); reload() }} onClose={() => setEditing(false)} />}
      <button type="button" className="text-[11px] font-mono text-cyan-300" aria-expanded={open} onClick={() => setOpen(o => !o)}>
        {open ? 'Hide runs and unmatched principals' : 'Show runs and unmatched principals'}
      </button>
      {open && (
        <div className="space-y-4">
          <RunsTable id={c.connector_id} refresh={tick + (c.last_sync_at || '')} />
          <UnmatchedList id={c.connector_id} refresh={tick + (c.last_sync_at || '')} />
        </div>
      )}
      {deleting && (
        <ConfirmDialog title="Delete connector" danger confirmLabel="Delete"
          body={<><p>Delete <b>{c.name}</b>?</p><p className="mt-2 text-xs text-gray-400">{DELETE_WARNING}</p></>}
          onConfirm={() => accountApi.deleteConnector(c.connector_id)}
          onClose={out => { setDeleting(false); if (out) reload() }} />
      )}
    </section>
  )
}

function ConnectorsPage() {
  const [{ data, loading, error }, reload] = useLoad(() => accountApi.connectors(), [])
  const f = useTableFilter(data || [], ['name', 'host', 'client_id', 'catalog_id', c => connectorStatus(c)], { noun: 'connector' })
  return (
    <div className="space-y-4 max-w-3xl" data-testid="account-connectors">
      <PageHeader title="Data connectors" />
      <p className="text-xs text-gray-400">About connectors <InfoTip label="What connectors do">A connector mirrors an external catalog into a read-only catalog here, kept current on a schedule. Edit its permissions and labels in the source, not here.</InfoTip></p>
      <CreateForm onCreated={reload} />
      {error && <Alert>{error}</Alert>}
      {loading && !data && <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>}
      {data && data.length === 0 && <p className="text-xs text-gray-600" data-testid="connectors-empty">No connectors yet.</p>}
      {f.bar}
      {f.shown.map(c => <ConnectorCard key={c.connector_id} c={c} reload={reload} />)}
    </div>
  )
}

export default function Connectors() {
  return <AccountGate><ConnectorsPage /></AccountGate>
}
