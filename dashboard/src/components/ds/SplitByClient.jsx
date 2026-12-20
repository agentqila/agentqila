import { useCallback, useEffect, useRef, useState } from 'react'
import { accountApi, wsApi } from '../../workspaceApi'
import { useStore } from '../../store'
import { localWorkspacesOn } from '../../ds/workspaceMode'
import { failureWords } from '../../ds/sampleOrg'
import { cardState, planLines, tableRows, routeRows, routeOptions, sinceWords, saveManifest, loadManifest, clearManifest, mergeManifest, ROUTE_ONLY_LABEL } from '../../ds/splitByClient'
import ConfirmDialog from './ConfirmDialog'
import { EnumSelect } from './ChoiceInputs'

const FOCUS = 'focus-visible:outline focus-visible:outline-2 focus-visible:outline-cyan-300 rounded'
const BTN = `px-3 py-1.5 rounded bg-cyan-500/10 text-cyan-300 text-xs font-semibold hover:bg-cyan-500/20 disabled:opacity-50 ${FOCUS}`
const LINK = `text-cyan-300 hover:underline text-xs ${FOCUS}`

/** "Split Default by client": the dry-run plan with counts, Apply with a confirm, and an Undo link after it. Presentational. */
export function SplitByClientView({ status, manifest, busy, message, onApply, onUndo, onDownload, onRouteOnly }) {
  const st = cardState(status)
  if (st.kind === 'noop' && !manifest) return null
  return (
    <section className="glass-card p-4 space-y-2" aria-labelledby="split-h" data-testid="split-card">
      <h2 id="split-h" className="text-sm font-bold text-white">Split Default by client</h2>
      {st.kind === 'loading' ? <p className="cc-text-meta text-gray-400" role="status" data-testid="split-loading">Checking what a split would do. Nothing is changed by looking.</p> : null}
      {st.kind === 'error' ? <p className="cc-text-meta text-amber-300" role="alert" data-testid="split-error">The plan could not be read ({st.words}). Nothing was changed; try again in a moment.</p> : null}
      {st.kind === 'refused' ? <p className="cc-text-meta text-amber-300" role="status" data-testid="split-refused">{st.words}</p> : null}
      {st.kind === 'refused' && st.canRouteOnly ? (
        <p className="cc-text-meta text-gray-400" data-testid="split-route-only-note">New runs can still be sorted: the three workspaces are created with the same privacy as Default, and new traffic from each client is routed to its workspace. Nothing already recorded is moved or changed.</p>
      ) : null}
      {st.kind === 'plan' ? (
        <>
          {st.routeOnly
            ? <p className="cc-text-meta text-gray-400">One workspace per client in the same department: Claude Code, Codex and Embedded agents. They start with the same privacy as the source and receive new runs only; history stays where it is.</p>
            : <p className="cc-text-meta text-gray-400">One workspace per client in the same department: Claude Code, Codex and Embedded agents. Existing runs, costs, traces and guard events are re-pointed (not copied) and can be restored from the undo file.</p>}
          <ul className="cc-text-meta text-gray-300 list-disc pl-5 space-y-0.5" data-testid="split-plan">{planLines(st.plan).map(l => <li key={l}>{l}</li>)}</ul>
          {st.routeOnly ? null : <details className="cc-text-meta text-gray-400">
            <summary className={`cursor-pointer ${FOCUS}`}>Rows changed, per table</summary>
            <table className="mt-1 text-xs text-gray-300"><tbody>{tableRows(st.plan).map(r => <tr key={r.table}><td className="pr-4 font-mono">{r.table}</td><td className="text-right">{r.rows.toLocaleString()}</td></tr>)}</tbody></table>
            <p className="mt-1">Left in place: {st.plan.left_in_place.map(x => x.table).join(', ')}.</p>
          </details>}
          <ul className="cc-text-meta text-amber-200/90 list-disc pl-5 space-y-0.5">{st.plan.risks.map(r => <li key={r}>{r}</li>)}</ul>
        </>
      ) : null}
      {st.kind === 'noop' ? <p className="cc-text-meta text-gray-300" data-testid="split-done">{st.routeOnly ? 'The client workspaces and the routing of new runs are already set up.' : 'Every run of these clients is already in its own workspace.'}</p> : null}
      {message ? <p className="cc-text-meta text-emerald-300" role="status" data-testid="split-status">{message}</p> : null}
      <div className="flex flex-wrap items-center gap-3 pt-1">
        {st.kind === 'refused' && st.canRouteOnly ? <button type="button" className={BTN} onClick={onRouteOnly} disabled={busy} data-testid="split-route-only">{ROUTE_ONLY_LABEL}</button> : null}
        {st.kind === 'plan' ? <button type="button" className={BTN} onClick={onApply} disabled={busy} data-testid="split-apply">{st.routeOnly ? ROUTE_ONLY_LABEL : 'Apply the split'}</button> : null}
        {manifest ? <button type="button" className={LINK} onClick={onUndo} disabled={busy} data-testid="split-undo">Undo the last split</button> : null}
        {manifest ? <button type="button" className={LINK} onClick={onDownload} data-testid="split-download">Download the undo file</button> : null}
      </div>
    </section>
  )
}

/** The connected card: null where the viewer is not an administrator or the workspaces UI is off. */
export function SplitByClientCard({ onChanged }) {
  const [status, setStatus] = useState({ loading: true })
  const [manifest, setManifest] = useState(loadManifest)
  const [dialog, setDialog] = useState(null)
  const [message, setMessage] = useState('')
  const [hidden, setHidden] = useState(false)
  const [routeOnly, setRouteOnly] = useState(false)
  const timer = useRef(null)
  const reloadWorkspaces = useStore(s => s.reloadWorkspaces)
  const read = useCallback((only = routeOnly) => accountApi.splitPlan('ws_default', !only).then(plan => setStatus({ plan }))
    .catch(e => { if (e && [401, 403, 404].includes(e.status)) setHidden(true); else setStatus({ error: (e && e.message) || 'unavailable' }) }), [routeOnly])
  useEffect(() => { read() }, [read])
  useEffect(() => () => { if (timer.current) clearTimeout(timer.current) }, [])
  const after = async () => { await read(); try { reloadWorkspaces && reloadWorkspaces() } catch { /* refreshed on its own */ } onChanged && onChanged() }
  // Route-only: the routes are switched on by a second apply once the proxy can have read the new workspaces' privacy settings.
  const followUp = seconds => {
    if (timer.current) clearTimeout(timer.current)
    timer.current = setTimeout(async () => {
      try {
        const out = await accountApi.splitApply('ws_default', false)
        if (out.action === 'waiting') return followUp(out.wait_s + 2)
        if (out.action === 'applied') {
          const merged = mergeManifest(loadManifest(), out.manifest)
          saveManifest(merged); setManifest(merged)
          setMessage('Client routing is on: new runs of each client now land in their workspace. Undo is available here and as a file.')
        }
        await after()
      } catch (e) { setMessage(`Client routing is not on yet (${failureWords(e)}). Apply again to retry.`) }
    }, Math.max(1, seconds) * 1000)
  }
  const apply = async () => {
    try {
      const out = await accountApi.splitApply('ws_default', !routeOnly)
      if (out.action === 'applied' && routeOnly) {
        const merged = mergeManifest(loadManifest(), out.manifest)
        saveManifest(merged); setManifest(merged)
        const waiting = (out.routes_pending || []).length > 0
        setMessage(waiting ? `Created the workspaces with the same privacy as Default. Client routing switches on in about ${out.wait_s + 2} seconds; history stays where it is.`
          : 'Client routing is on. History stays where it is. Undo is available here and as a file.')
        if (waiting) followUp(out.wait_s + 2)
      } else if (out.action === 'applied') { saveManifest(out.manifest); setManifest(out.manifest); setMessage(`Moved ${out.plan.totals.runs.toLocaleString()} runs. Undo is available here and as a file.`) }
      else if (out.action === 'waiting') { setMessage(`Client routing switches on in about ${out.wait_s + 2} seconds.`); followUp(out.wait_s + 2) }
      else setMessage('Nothing to move.')
      await after()
    } catch (e) { throw new Error(failureWords(e)) }
  }
  const undo = async () => {
    try {
      const out = await accountApi.splitUndo(manifest)
      clearManifest(); setManifest(null)
      const n = Object.values(out.restored || {}).reduce((a, b) => a + b, 0)
      setMessage(`Restored ${n.toLocaleString()} rows.`)
      await after()
    } catch (e) { throw new Error(failureWords(e)) }
  }
  const download = () => {
    const url = URL.createObjectURL(new Blob([JSON.stringify(manifest, null, 1)], { type: 'application/json' }))
    const a = document.createElement('a'); a.href = url; a.download = 'split-by-client-undo.json'; a.click(); URL.revokeObjectURL(url)
  }
  if (hidden) return null
  return <>
    <SplitByClientView status={status} manifest={manifest} busy={!!dialog} message={message} onApply={() => setDialog('apply')} onUndo={() => setDialog('undo')} onDownload={download} onRouteOnly={() => { setStatus({ loading: true }); setRouteOnly(true) }} />
    {dialog === 'apply' ? <ConfirmDialog title={routeOnly ? 'Create the client workspaces?' : 'Split Default by client?'} confirmLabel={routeOnly ? ROUTE_ONLY_LABEL : 'Apply the split'} onClose={() => setDialog(null)} onConfirm={apply}
      body={routeOnly
        ? <p>This creates the three workspaces with the same members and privacy mode as Default, then routes new runs of each client to them. No existing run is moved or changed, and you can undo it.</p>
        : <p>This moves the runs listed in the plan into their own workspaces in one step. Nothing is copied or deleted, and you can undo it.</p>} /> : null}
    {dialog === 'undo' ? <ConfirmDialog title="Undo the split?" confirmLabel="Restore" danger onClose={() => setDialog(null)} onConfirm={undo}
      body={<p>The moved runs go back to where they were. Rows moved on since are left where they are. The empty workspaces the split made are removed.</p>} /> : null}
  </>
}

/** Client routing (local installs): for each client, the workspace its new runs land in. Presentational. */
export function ClientRoutingView({ state, busy, message, onChange }) {
  const rows = routeRows(state)
  const opts = routeOptions(state)
  return (
    <section className="glass-card p-4 space-y-2" aria-labelledby="routing-h" data-testid="client-routing">
      <h2 id="routing-h" className="text-sm font-bold text-white">Client routing</h2>
      <p className="cc-text-meta text-gray-400">Runs from a client without a workspace token land in the workspace chosen here; any other client lands in the Default workspace. A token still wins. Only new runs are affected.</p>
      <ul className="space-y-2">
        {rows.map(r => (
          <li key={r.client} className="flex flex-wrap items-start gap-x-3 gap-y-1 text-xs text-gray-200" data-testid={`route-${r.client}`}>
            <label htmlFor={r.fixed ? undefined : `route-${r.client}-ws`} className="w-36 shrink-0 pt-1">Runs from <span className="font-semibold">{r.label}</span> land in</label>
            {r.fixed
              ? <span className="pt-1 text-gray-400" data-testid={`route-${r.client}-fixed`}>Its credential's workspace</span>
              : <EnumSelect id={`route-${r.client}-ws`} value={r.workspace_id} rows={opts} onChange={w => onChange(r.client, w)} testid={`route-${r.client}-select`} />}
            <span className="basis-full sm:basis-auto sm:flex-1 pt-1 text-gray-400" data-testid={`route-${r.client}-since`}>{sinceWords(r)}</span>
          </li>))}
      </ul>
      {busy ? <p className="cc-text-meta text-gray-400" role="status">Saving…</p> : null}
      {message ? <p className="cc-text-meta text-emerald-300" role="status" data-testid="routing-status">{message}</p> : null}
    </section>
  )
}

/** The connected panel: null in shared mode or with workspaces off (the mapping is a single-user install's setting). */
export function ClientRouting() {
  const local = localWorkspacesOn(useStore(s => s.catalogContext))
  const [state, setState] = useState(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const read = useCallback(() => wsApi.attribution('ws_default').then(s => { setState(s); setError('') }).catch(e => setError((e && e.message) || 'unavailable')), [])
  useEffect(() => { if (local) read() }, [local, read])
  if (!local) return null
  if (error) return <p className="cc-text-meta text-amber-300" role="alert" data-testid="routing-error">Client routing could not be read ({error}).</p>
  if (!state) return <p className="cc-text-meta text-gray-400" role="status" data-testid="routing-loading">Reading client routing.</p>
  const change = (client, ws) => {
    setBusy(true); setMessage('')
    const p = ws ? wsApi.mapProfile(ws, client) : wsApi.unmapProfile((state.mappings.find(m => m.client_profile === client) || {}).workspace_id || 'ws_default', client)
    p.then(() => { setMessage(ws ? `New ${client} runs now land in ${(state.workspaces.find(w => w.id === ws) || {}).name || ws}.` : `${client} has no rule any more.`); return read() })
      .catch(e => setMessage(`Not saved: ${(e && e.message) || e}`)).finally(() => setBusy(false))
  }
  return <ClientRoutingView state={state} busy={busy} message={message} onChange={change} />
}
